"""Declaration admission, field validation and adoption use the public surfaces."""

import io
import json

import pytest
from django.apps import apps
from django.core import checks
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, models, transaction
from django.db.migrations.state import ProjectState
from django.test.utils import CaptureQueriesContext

from rebac import sudo
from rebac.backends import reset_backend
from rebac.errors import LineageValidationError, RebacError
from rebac.models import SchemaRelation
from rebac.schema import LineageBinding, ParseError, parse_zed, render_zed
from rebac.testing import install_schema
from spec.app.models import TreeChild, TreeNode
from spec.test_lineage_backing import BINDING, SCHEMA, node, policy

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.contract("SCHEMA.lineage-declaration")
@pytest.mark.parametrize("change", [{"width": None}, {"width": 0}, {"width": True}, {"width": 1.5}, {"encoding": {"width": 6}}, {"segment": "parent__id"}, {"scope": ["space", "space"]}, {"path": "parent"}, {"scope": ["path"]}])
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
    historical.objects.filter(pk=stored.pk).update(backing={"kind": "lineage", "path": "path", "parent": "parent"})
    reset_backend()
    issues = checks.run_checks(tags=["rebac"])
    [error] = [issue for issue in issues if issue.id == "rebac.E029"]
    assert "width" in error.msg
    assert not [issue for issue in issues if issue.id == "rebac.E009"]
    call_command("rebac", "sync", force_overwrite=True, yes=True, stdout=output, stderr=output)
    reset_backend()
    assert not [issue for issue in checks.run_checks(tags=["rebac"]) if issue.id == "rebac.E029"]


@pytest.mark.contract("SCHEMA.lineage-declaration")
def test_missing_width_source_is_actionable(tmp_path, monkeypatch):
    source = tmp_path / "permissions.zed"
    source.write_text(SCHEMA.replace(',"width":6', ""))
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    issues = checks.run_checks(tags=["rebac"])
    assert any(issue.id == "rebac.E029" and "width" in issue.msg and "add" in issue.msg.lower() for issue in issues)


@pytest.mark.contract("SCHEMA.lineage-model")
@pytest.mark.parametrize("change,reason", [({"path": "space"}, "CharField"), ({"parent": "owner"}, "foreign key"), ({"scope": ["missing"]}, "scope"), ({"segment": "name"}, "integer")])
def test_model_fit_checks(policy, change, reason):
    policy.set_schema(parse_zed(SCHEMA.replace(BINDING, json.dumps(json.loads(BINDING) | change))))
    assert any(issue.id == "rebac.E009" and reason in issue.msg for issue in checks.run_checks(tags=["rebac"]))


@pytest.mark.contract("SCHEMA.lineage-model")
@pytest.mark.parametrize("manager", ["objects", "_rebac_base"])
def test_lineage_requires_owned_querysets(policy, monkeypatch, manager):
    # Changing the public manager's queryset class models an unowned consumer manager.
    monkeypatch.setattr(TreeNode._meta.managers_map[manager], "_queryset_class", models.QuerySet)
    assert any(issue.id == "rebac.E009" and "TrackedQuerySet" in issue.msg for issue in checks.run_checks(tags=["rebac"]))


@pytest.mark.contract("SCHEMA.lineage-model")
def test_model_width_recursive_arrow_and_inherited_columns(policy, monkeypatch):
    monkeypatch.setattr(TreeNode._meta.get_field("path"), "max_length", 7)
    assert any(issue.id == "rebac.E009" and "one" in issue.msg for issue in checks.run_checks(tags=["rebac"]))
    monkeypatch.undo()
    policy.set_schema(parse_zed(SCHEMA.replace("permission lineal = lineage->base", "permission lineal = lineage->recursive\n permission recursive = (base + parent->recursive)")))
    assert any(issue.id == "rebac.E009" and "recursive" in issue.msg for issue in checks.run_checks(tags=["rebac"]))
    policy.set_schema(parse_zed('definition tree/child {\n relation lineage: tree/child // rebac:lineage={"path":"path","parent":"parent","width":6}\n}'))
    assert TreeChild._meta.get_field("path").model is TreeNode
    assert any(issue.id == "rebac.E009" and "own table" in issue.msg for issue in checks.run_checks(tags=["rebac"]))


@pytest.mark.contract("SCHEMA.lineage-model")
def test_collation_probe_is_explicit_and_failure_keeps_transaction(policy, monkeypatch):
    monkeypatch.setattr(TreeNode._meta.get_field("path"), "db_collation", "missing_tree_collation")
    assert not [issue for issue in checks.run_checks(tags=["rebac"], databases=[]) if issue.id == "rebac.E009"]
    with transaction.atomic():
        errors = [issue for issue in checks.run_checks(tags=["rebac"], databases=["default"]) if issue.id == "rebac.E009"]
        assert any("cannot check" in issue.msg for issue in errors)
        assert not connection.needs_rollback
        assert TreeNode._base_manager.count() == 0


@pytest.mark.contract("SCHEMA.W020", "SCHEMA.W021")
@pytest.mark.parametrize("operation", [models.SET_NULL, models.SET_DEFAULT, models.SET(None), models.DO_NOTHING, models.DB_CASCADE, models.DB_SET_NULL, models.DB_SET_DEFAULT])
def test_parent_delete_and_duplicate_path_warnings(policy, monkeypatch, operation):
    monkeypatch.setattr(TreeNode._meta.get_field("parent").remote_field, "on_delete", operation)
    issues = checks.run_checks(tags=["rebac"])
    assert any(issue.id == "rebac.W020" and "fail closed" in issue.msg for issue in issues)
    assert any(issue.id == "rebac.W021" and "UniqueConstraint" in issue.hint for issue in issues)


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
def test_adoption_command_reports_rule_violations_and_checks_prefixes(policy):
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
        call_command("rebac", "lineage", "tree/node", "--check", "--binding=" + BINDING, stdout=output)
    text = output.getvalue()
    for pk in (2, 3, 4, 5):
        assert f"tree/node:{pk}" in text
    assert "tree/node:6:" not in text  # empty paths satisfy the same rule
    queries = [q["sql"] for q in captured.captured_queries if "spec_app_treenode" in q["sql"]]
    assert any(" IN " in query and "path" in query for query in queries)
    assert not any("LIKE" in query for query in queries)


@pytest.mark.contract("CMD.lineage")
def test_adoption_before_declaration_and_success(policy):
    with sudo(reason="adoption"):
        root = node(1)
        node(2, root)
    # Pre-adoption has the same models but no installed lineage relation.
    install_schema("definition tree/node {}")
    call_command("rebac", "lineage", "tree/node", "--check", "--binding=" + BINDING, stdout=io.StringIO())
