"""Declaration admission, field validation and adoption use the public surfaces."""

import copy
import io
import json
import re
from dataclasses import replace

import pytest
from django.apps import apps
from django.core import checks
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, connections, models, router, transaction
from django.db.migrations.state import ProjectState
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from rebac import ObjectRef, SchemaError, SubjectRef, backend, sudo
from rebac.backends import reset_backend
from rebac.errors import LineageValidationError, RebacError
from rebac.models import SchemaRelation
from rebac.schema import LineageBinding, ParseError, parse_zed, render_zed, validate_schema
from rebac.schema.ast import backing_from_dict, backing_to_dict
from rebac.schema.introspection import live_backed_resource_types
from rebac.testing import install_schema
from spec.app.models import TreeChild, TreeNode
from spec.test_lineage_backing import BINDING, SCHEMA, allowed, node, people, ref, subject
from spec.test_lineage_backing import policy as policy

pytestmark = pytest.mark.django_db(transaction=True, databases="__all__")


@pytest.mark.contract("SCHEMA.lineage-declaration")
@pytest.mark.parametrize(
    "change",
    [
        {"width": None},
        {"width": 0},
        {"width": True},
        {"width": 1.5},
        {"width": -1},
        {"width": "6"},
        {"scope": "space"},
        {"path": "parent__path"},
        {"segment": None},
        {"filters": {}},
        {"kind": "lineage"},
        {"encoding": {"width": 6}},
        {"segment": "parent__id"},
        {"scope": ["space", "space"]},
        {"path": "parent"},
        {"scope": ["path"]},
    ],
)
def test_invalid_declaration(change):
    body = json.loads(BINDING) | change
    if change == {"width": None}:
        del body["width"]
    with pytest.raises(ParseError):
        parse_zed(SCHEMA.replace(BINDING, json.dumps(body)))


@pytest.mark.contract("SCHEMA.lineage-declaration")
def test_codec_sync_and_build_are_deterministic(tmp_path, monkeypatch):
    source = tmp_path / "permissions.zed"
    source.write_text(SCHEMA)
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    schema = parse_zed(SCHEMA)
    assert {"tree/node", "tree/child", "tree/leaf"} <= live_backed_resource_types(schema)
    for scope in ((), ("space", "zone")):
        binding = LineageBinding(path="path", parent="parent", width=6, scope=scope)
        assert backing_from_dict(json.loads(json.dumps(backing_to_dict(binding)))) == binding
    rendered = render_zed(schema)
    assert render_zed(parse_zed(rendered)) == rendered
    assert '"width":6' in rendered
    assert "rebac:lineage" not in render_zed(schema, include_backing=False)
    output = io.StringIO()
    call_command("rebac", "sync", stdout=output, stderr=output)
    stored = SchemaRelation.objects.get(definition__resource_type="tree/node", name="lineage")
    assert stored.backing == {"kind": "lineage", **json.loads(BINDING)}
    call_command("rebac", "sync", check=True, stdout=output, stderr=output)
    historical = ProjectState.from_apps(apps).apps.get_model("rebac", "SchemaRelation")
    historical.objects.filter(pk=stored.pk).update(
        backing={"kind": "lineage", "path": "path", "parent": "parent"}
    )
    reset_backend()
    issues = checks.run_checks(tags=["rebac"])
    [error] = [issue for issue in issues if issue.id == "rebac.E029"]
    assert "width" in error.msg
    assert not [issue for issue in issues if issue.id == "rebac.E009"]
    call_command("rebac", "sync", force_overwrite=True, yes=True, stdout=output, stderr=output)
    reset_backend()
    assert not [issue for issue in checks.run_checks(tags=["rebac"]) if issue.id == "rebac.E029"]
    relation = next(
        r for r in backend().schema().get_definition("tree/node").relations if r.name == "lineage"
    )
    assert relation.backing == LineageBinding(
        path="path", parent="parent", width=6, scope=("space", "zone")
    )
    outputs = [tmp_path / "first.zed", tmp_path / "second.zed"]
    for target in outputs:
        call_command("rebac", "build-zed", out=str(target), stdout=output)
    assert outputs[0].read_bytes() == outputs[1].read_bytes()
    assert b"use typechecking" in outputs[0].read_bytes()
    assert b"rebac:lineage" not in outputs[0].read_bytes()


@pytest.mark.contract("SCHEMA.lineage-declaration")
def test_missing_width_source_is_actionable(tmp_path, monkeypatch):
    source = tmp_path / "permissions.zed"
    source.write_text(SCHEMA.replace(',"width":6', ""))
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    issues = checks.run_checks(tags=["rebac"])
    assert any(
        issue.id == "rebac.E029" and "width" in issue.msg and "add" in issue.msg.lower()
        for issue in issues
    )


@pytest.mark.contract("SCHEMA.lineage-model")
@pytest.mark.parametrize(
    "change,reason",
    [
        ({"path": "serial"}, "CharField"),
        ({"parent": "owner"}, "foreign key"),
        ({"parent": "name"}, "foreign key"),
        ({"path": "missing"}, "missing path"),
        ({"scope": ["missing"]}, "scope"),
        ({"segment": "name"}, "integer"),
    ],
)
def test_model_fit_checks(policy, change, reason):
    policy.set_schema(parse_zed(SCHEMA.replace(BINDING, json.dumps(json.loads(BINDING) | change))))
    assert any(
        issue.id == "rebac.E009" and reason in issue.msg
        for issue in checks.run_checks(tags=["rebac"])
    )
    with pytest.raises(SchemaError, match=r"rebac\.E009"):
        policy.has_access(
            subject=SubjectRef.of("auth/user", "7"),
            action="lineal",
            resource=ObjectRef("tree/node", "1"),
        )
    assert not policy.has_access(
        subject=SubjectRef.of("auth/user", "7"), action="base", resource=ObjectRef("tree/node", "1")
    )


@pytest.mark.contract("SCHEMA.lineage-model")
@pytest.mark.parametrize("manager", ["objects", "_rebac_base"])
def test_lineage_requires_owned_querysets(policy, monkeypatch, manager):
    # Changing the public manager's queryset class models an unowned consumer manager.
    monkeypatch.setattr(TreeNode._meta.managers_map[manager], "_queryset_class", models.QuerySet)
    assert any(
        issue.id == "rebac.E009" and "TrackedQuerySet" in issue.msg
        for issue in checks.run_checks(tags=["rebac"])
    )


@pytest.mark.contract("SCHEMA.lineage-model")
def test_model_width_recursive_arrow_and_inherited_columns(policy, monkeypatch):
    monkeypatch.setattr(TreeNode._meta.get_field("path"), "max_length", 7)
    assert any(
        issue.id == "rebac.E009" and "one" in issue.msg
        for issue in checks.run_checks(tags=["rebac"])
    )
    monkeypatch.undo()
    policy.set_schema(
        parse_zed(
            SCHEMA.replace(
                "permission lineal = lineage->base",
                "permission lineal = lineage->recursive\n permission recursive = (base + parent->recursive)",
            )
        )
    )
    assert any(
        issue.id == "rebac.E009" and "recursive" in issue.msg
        for issue in checks.run_checks(tags=["rebac"])
    )
    policy.set_schema(
        parse_zed(
            'definition tree/child {\n relation lineage: tree/child // rebac:lineage={"path":"path","parent":"parent","width":6}\n}'
        )
    )
    assert TreeChild._meta.get_field("path").model is TreeNode
    assert any(
        issue.id == "rebac.E009" and "own table" in issue.msg
        for issue in checks.run_checks(tags=["rebac"])
    )


@pytest.mark.contract("SCHEMA.lineage-model")
def test_collation_probe_is_explicit_and_failure_keeps_transaction(policy, monkeypatch):
    monkeypatch.setattr(TreeNode._meta.get_field("path"), "db_collation", "missing_tree_collation")
    assert not [
        issue
        for issue in checks.run_checks(tags=["rebac"], databases=[])
        if issue.id == "rebac.E009"
    ]
    with transaction.atomic():
        errors = [
            issue
            for issue in checks.run_checks(tags=["rebac"], databases=["default"])
            if issue.id == "rebac.E009"
        ]
        assert any("cannot check" in issue.msg for issue in errors)
        assert not connection.needs_rollback
        assert TreeNode._base_manager.count() == 0


@pytest.mark.contract("SCHEMA.W020", "SCHEMA.W021")
@pytest.mark.parametrize(
    "operation",
    [
        models.SET_NULL,
        models.SET_DEFAULT,
        models.SET(None),
        models.DO_NOTHING,
        models.DB_CASCADE,
        models.DB_SET_NULL,
        models.DB_SET_DEFAULT,
    ],
)
def test_parent_delete_and_duplicate_path_warnings(policy, monkeypatch, operation):
    monkeypatch.setattr(TreeNode._meta.get_field("parent").remote_field, "on_delete", operation)
    issues = checks.run_checks(tags=["rebac"])
    assert any(issue.id == "rebac.W020" for issue in issues) is (operation is not models.DB_CASCADE)
    assert not any(issue.id == "rebac.W021" for issue in issues)


@pytest.mark.contract("WRT.lineage-instance")
def test_field_validator_and_library_error_are_django_validation_errors(policy, monkeypatch):
    validator = LineageBinding(path="path", parent="parent", width=6).path_validator()
    field = TreeNode._meta.get_field("path")
    monkeypatch.setattr(field, "validators", [*field.validators, validator])
    with sudo(reason="full clean"):
        row = node(1)
        row.path = "/2"
        with pytest.raises(ValidationError):
            row.full_clean(exclude=["owner"])
        with pytest.raises(LineageValidationError) as error:
            row.save()
        assert isinstance(error.value, (ValidationError, RebacError))


@pytest.mark.contract("CMD.lineage", "WRT.lineage-instance")
def test_adoption_command_applies_only_the_row_predicate(policy):
    with sudo(reason="adoption fixture"):
        root = node(1, space=1)
        for pk in range(2, 6):
            node(pk, root)
        TreeNode.objects.create(pk=6, path="")
    historical = ProjectState.from_apps(apps).apps.get_model("spec_app", "TreeNode")
    historical.objects.filter(pk=2).update(path="/2")
    historical.objects.filter(pk=3).update(space=2)
    historical.objects.filter(pk=4).update(parent_id=None)
    historical.objects.filter(pk=5).update(path="/000001/000099/")
    output = io.StringIO()
    with CaptureQueriesContext(connection) as captured, pytest.raises(CommandError):
        call_command(
            "rebac", "lineage", "tree/node", "--check", "--binding=" + BINDING, stdout=output
        )
    text = output.getvalue()
    for pk in (2, 3, 4, 5):
        assert f"tree/node:{pk}" in text
    assert "tree/node:6:" not in text  # empty paths satisfy the same rule
    queries = [q["sql"] for q in captured.captured_queries if "spec_app_treenode" in q["sql"]]
    assert len(queries) == 2  # one batch and the empty end page; no per-row ancestor pass
    assert not any("LIKE" in query for query in queries)


@pytest.mark.contract("CMD.lineage")
def test_adoption_before_declaration_and_success(policy):
    with sudo(reason="adoption"):
        root = node(1)
        node(2, root)
    # Pre-adoption has the same models but no installed lineage relation.
    install_schema("definition tree/node {}")
    call_command(
        "rebac", "lineage", "tree/node", "--check", "--binding=" + BINDING, stdout=io.StringIO()
    )


@pytest.mark.contract("SCHEMA.lineage-declaration")
@pytest.mark.parametrize("body", ['"path"', "{}", '{"path":"path"}', '{"parent":"parent"}'])
def test_malformed_binding_body_is_refused(body):
    with pytest.raises(ParseError):
        parse_zed(SCHEMA.replace(BINDING, body))


@pytest.mark.contract("SCHEMA.lineage-declaration")
@pytest.mark.parametrize(
    "subject",
    ["auth/user", "tree/node#parent", "tree/node:*", "tree/node:root", "tree/node | auth/user"],
)
def test_lineage_subject_restrictions_are_admitted_once(subject, tmp_path, monkeypatch):
    zed = SCHEMA.replace("relation lineage: tree/node", "relation lineage: " + subject)
    assert validate_schema(parse_zed(zed))
    source = tmp_path / "permissions.zed"
    source.write_text(zed)
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    assert any(issue.id == "rebac.E029" for issue in checks.run_checks(tags=["rebac"]))


@pytest.mark.contract("SCHEMA.lineage-model")
@pytest.mark.parametrize(
    "field_type,length",
    [
        (models.TextField, None),
        (models.TextField, 255),
        (models.CharField, None),
        (models.CharField, 0),
        (models.CharField, 7),
    ],
)
def test_lineage_needs_bounded_charfield(policy, monkeypatch, field_type, length):
    original = TreeNode._meta.get_field
    replacement = field_type(max_length=length)
    replacement.set_attributes_from_name("path")
    replacement.model = TreeNode
    monkeypatch.setattr(
        TreeNode._meta, "get_field", lambda name: replacement if name == "path" else original(name)
    )
    assert any(
        issue.id == "rebac.E009" and "CharField" in issue.msg
        for issue in checks.run_checks(tags=["rebac"])
    )


@pytest.mark.contract("SCHEMA.lineage-model", "SCHEMA.lineage-declaration")
def test_programmatic_width_is_validated(policy):
    schema = policy.schema()
    definition = schema.get_definition("tree/node")
    relations = tuple(
        replace(r, backing=replace(r.backing, width=0)) if r.name == "lineage" else r
        for r in definition.relations
    )
    with pytest.raises(SchemaError, match="width"):
        policy.set_schema(
            replace(
                schema,
                definitions=tuple(
                    replace(d, relations=relations) if d.resource_type == "tree/node" else d
                    for d in schema.definitions
                ),
            )
        )


@pytest.mark.contract("SCHEMA.lineage-declaration")
def test_documented_lineage_fragments_parse():
    zed = """
definition storage/folder {
 relation drive: storage/drive // rebac:field=drive
 relation owner: auth/user // rebac:field=owner
 relation lineage: storage/folder // rebac:lineage={"path":"path","parent":"parent","scope":["drive"],"width":12}
 permission read = (drive->read + lineage->owner)
}
definition catalog/item {
 relation viewer: auth/user | auth/group#member
 relation lineage: catalog/item // rebac:lineage={"path":"path","parent":"parent","scope":["collection"],"width":12}
 permission read = lineage->viewer
}
"""
    assert not validate_schema(parse_zed(zed), allow_undefined_types=True)


@pytest.mark.contract("SCHEMA.lineage-model", "SEM.lineage-range", "WRT.lineage-squatting")
def test_collations_keep_decimal_paths_safe(policy, monkeypatch):
    field = TreeNode._meta.get_field("path")
    if connection.vendor == "sqlite":
        # A path containing letters is now refused even on a NOCASE column.
        original = copy.copy(field)
        changed = copy.copy(field)
        changed.db_collation = "nocase"
        with connection.schema_editor() as editor:
            editor.alter_field(TreeNode, original, changed)
        field.db_collation = "nocase"
        try:
            with sudo(reason="decimal NOCASE"):
                with pytest.raises(LineageValidationError):
                    TreeNode.objects.create(pk=1, path="/a/")
                alice, bob = people()
                root = node(1, owner=alice)
                child = node(2, root, owner=bob)
                node(10, owner=bob)
            assert allowed(policy, subject(alice)) == {"1", "2"}
            assert policy.has_access(subject=subject(alice), action="lineal", resource=ref(child))
            assert not [
                i
                for i in checks.run_checks(tags=["rebac"], databases=["default"])
                if i.id == "rebac.E009"
            ]
        finally:
            field.db_collation = original.db_collation
            with connection.schema_editor() as editor:
                editor.alter_field(TreeNode, changed, original)

        def numeric(left, right):
            def key(value):
                return [
                    int(part) if part.isdigit() else part for part in re.split(r"([0-9]+)", value)
                ]

            return (key(left) > key(right)) - (key(left) < key(right))

        connection.connection.create_collation("tree_order", numeric)
        monkeypatch.setattr(field, "db_collation", "tree_order")
        try:
            assert any(
                i.id == "rebac.E009" and "numeric" in i.msg
                for i in checks.run_checks(tags=["rebac"], databases=["default"])
            )
        finally:
            connection.connection.create_collation("tree_order", None)
    else:
        # The actual C/ICU column read cases live in the vendor suite.
        assert not [
            i
            for i in checks.run_checks(tags=["rebac"], databases=["default"])
            if i.id == "rebac.E009"
        ]


@pytest.mark.contract("CMD.lineage")
@pytest.mark.parametrize(
    "corrupt", ["path", "scope", "parent", "empty-parent", "skipped", "segment"]
)
def test_command_exit_and_limited_output(policy, corrupt):
    from rebac.management.commands.rebac import Command

    with sudo(reason="adoption diagnostics"):
        root = node(1, space=1)
        node(2, root)
        middle = node(3, root)
    historical = ProjectState.from_apps(apps).apps.get_model("spec_app", "TreeNode")
    if corrupt == "empty-parent":
        historical.objects.filter(pk=1).update(path="")
    else:
        values = {
            "path": {"path": "/2"},
            "scope": {"space": None},
            "parent": {"parent_id": None},
            "skipped": {"path": middle.path + "000002/"},
            "segment": {"path": "/000001/999999/"},
        }[corrupt]
        historical.objects.filter(pk=2).update(**values)
    out, err = io.StringIO(), io.StringIO()
    command = Command(stdout=out, stderr=err)
    with pytest.raises(SystemExit) as caught:
        command.run_from_argv(
            [
                "manage.py",
                "rebac",
                "--skip-checks",
                "lineage",
                "--check",
                "--batch-size=1",
                "--limit=0",
            ]
        )
    assert caught.value.code == 1
    assert "row(s) disagree" in out.getvalue()
    assert "tree/node:2:" not in out.getvalue()
    assert "CommandError" in err.getvalue()


@pytest.mark.contract("CMD.lineage")
@pytest.mark.parametrize(
    "arguments",
    [
        ("--binding={}",),
        ("tree/node", "--binding=[]"),
        ("tree/node", "--binding={bad"),
        ("--batch-size=0",),
        ("--limit=-1",),
    ],
)
def test_command_invalid_arguments(policy, arguments):
    with pytest.raises(CommandError):
        call_command("rebac", "lineage", *arguments, stdout=io.StringIO())


@pytest.mark.contract("SCHEMA.W021")
@pytest.mark.parametrize(
    "condition,nulls_distinct,warning",
    [
        (None, False, False),
        (~models.Q(path=""), False, False),
        (models.Q(name="protected"), False, True),
        (None, None, True),
        (~models.Q(path=""), True, True),
    ],
)
def test_uniqueness_warning_requires_all_nonempty_paths(
    policy, monkeypatch, condition, nulls_distinct, warning
):
    install_schema(SCHEMA.replace(BINDING, BINDING[:-1] + ',"segment":"serial"}'), backend=policy)
    warning = warning or not connection.features.supports_nulls_distinct_unique_constraints
    monkeypatch.setattr(
        TreeNode._meta,
        "constraints",
        [
            models.UniqueConstraint(
                fields=["space", "zone", "path"],
                name="lineage_path_unique",
                condition=condition,
                nulls_distinct=nulls_distinct,
            )
        ],
    )
    issues = checks.run_checks(tags=["rebac"], databases=["default"])
    assert any(issue.id == "rebac.W021" for issue in issues) is warning, [
        issue.msg for issue in issues if issue.id == "rebac.W021"
    ]
    # Without a database selection Django supplies all aliases; the constraint
    # must hold on each alias that can host this model.
    all_warning = warning or any(
        not db.features.supports_nulls_distinct_unique_constraints
        for db in connections.all()
        if router.allow_migrate_model(db.alias, TreeNode)
    )
    issues = checks.run_checks(tags=["rebac"])
    assert any(issue.id == "rebac.W021" for issue in issues) is all_warning


@pytest.mark.contract("SCHEMA.W021")
@pytest.mark.parametrize("hosts_model", [False, True])
def test_uniqueness_warning_respects_migration_router(policy, hosts_model):
    install_schema(SCHEMA.replace(BINDING, BINDING[:-1] + ',"segment":"serial"}'), backend=policy)

    class Router:
        def allow_migrate(self, db, app_label, model_name=None, **hints):
            if app_label == "spec_app" and model_name == "treenode":
                return hosts_model
            return None

    with override_settings(DATABASE_ROUTERS=[Router()]):
        issues = checks.run_checks(tags=["rebac"], databases=["default"])
    assert any(issue.id == "rebac.W021" for issue in issues) is hosts_model


@pytest.mark.contract("SCHEMA.W021")
def test_explicit_segment_unique_together_is_honoured(policy, monkeypatch):
    binding = '{"parent":"parent","path":"path","scope":["name"],"width":6,"segment":"serial"}'
    install_schema(SCHEMA.replace(BINDING, binding), backend=policy)
    monkeypatch.setattr(TreeNode._meta, "unique_together", (("name", "path"),))
    assert not any(issue.id == "rebac.W021" for issue in checks.run_checks(tags=["rebac"]))


@pytest.mark.contract("SCHEMA.W020")
def test_scope_foreign_key_delete_handler_warns(policy):
    install_schema(
        SCHEMA.replace(BINDING, BINDING.replace('["space","zone"]', '["partition"]')),
        backend=policy,
    )
    assert any(
        issue.id == "rebac.W020" and "partition" in issue.msg
        for issue in checks.run_checks(tags=["rebac"])
    )


@pytest.mark.contract("CMD.lineage")
def test_adoption_does_not_blame_valid_rows_for_an_invalid_prefix_peer(policy):
    with sudo(reason="adoption peers"):
        node(1)
    historical = ProjectState.from_apps(apps).apps.get_model("spec_app", "TreeNode")
    historical.objects.create(pk=999, path="/000001/")
    out = io.StringIO()
    with pytest.raises(CommandError):
        call_command("rebac", "lineage", "--check", stdout=out)
    assert "tree/node:999:" in out.getvalue()
    assert "tree/node:1:" not in out.getvalue()
