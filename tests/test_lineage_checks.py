"""Lineage declarations under 0.42.0's schema and audit checks."""

import io
import json

import pytest
from django.apps import apps
from django.core import checks
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.db import connection, transaction
from django.db.migrations.state import ProjectState
from django.test import override_settings

from rebac import ObjectRef, RelationshipTuple, SubjectRef, sudo, write_relationships
from rebac.backends import backend, reset_backend
from rebac.checks import check_field_backed_relations
from rebac.models import PermissionAuditEvent, SchemaRelation, active_relationship_model
from rebac.testing import install_schema

from .test_lineage_encoding import ENCODED, ENCODED_SCHEMA, ENCODING
from .testapp.models import TreeChild, TreeNode

pytestmark = pytest.mark.django_db


@pytest.fixture
def source(tmp_path, monkeypatch):
    path = tmp_path / "permissions.zed"
    path.write_text(
        ENCODED_SCHEMA + "\ndefinition blog/subjectcontainer { relation member: auth/user }\n"
    )
    monkeypatch.setattr(apps.get_app_config("testapp"), "rebac_schema", str(path), raising=False)
    return path


@pytest.mark.parametrize("malformed", ["subject", "encoding", "list_filter"])
def test_e029_reports_invalid_lineage_sources(source, malformed):
    if malformed == "subject":
        text = ENCODED_SCHEMA.replace("relation lineage: tree/node", "relation lineage: auth/user")
        reason = "must name its own type"
    elif malformed == "encoding":
        body = {**json.loads(ENCODED), "encoding": {**ENCODING, "width": 0}}
        text = ENCODED_SCHEMA.replace(ENCODED, json.dumps(body))
        reason = "width"
    else:
        text = ENCODED_SCHEMA.replace(
            "rebac:field=owner", 'rebac:field={"path":"owner","filters":{"name__in":["a"]}}'
        )
        reason = "scalar"
    source.write_text(text)
    issues = checks.run_checks(tags=["rebac"])
    assert any(issue.id == "rebac.E029" and reason in issue.msg for issue in issues), issues


def test_e029_stored_lineage_encoding_has_one_diagnostic_and_sync_repairs_it(source):
    output = io.StringIO()
    call_command("rebac", "sync", stdout=output, stderr=output, skip_checks=False)
    assert not [
        issue
        for issue in checks.run_checks(tags=["rebac"])
        if issue.id in {"rebac.E029", "rebac.E030"}
    ]
    stored = SchemaRelation.objects.get(definition__resource_type="tree/node", name="lineage")
    historical = ProjectState.from_apps(apps).apps.get_model("rebac", "SchemaRelation")
    historical.objects.filter(pk=stored.pk).update(
        backing={**stored.backing, "encoding": {**ENCODING, "width": 0}}
    )
    reset_backend()
    issues = checks.run_checks(tags=["rebac"])
    [error] = [issue for issue in issues if issue.id == "rebac.E029"]
    assert "width" in error.msg and "rebac sync" in error.hint
    assert not [issue for issue in issues if issue.id == "rebac.E009"]
    call_command(
        "rebac",
        "sync",
        force_overwrite=True,
        yes=True,
        skip_checks=False,
        stdout=output,
        stderr=output,
    )
    reset_backend()
    assert not [issue for issue in checks.run_checks(tags=["rebac"]) if issue.id == "rebac.E029"]
    assert backend().schema().get_definition("tree/node").relations


@pytest.mark.parametrize("mode", ["split", "excluded"])
def test_lineage_keeps_e030_routing_and_migration_checks(mode):
    install_schema(ENCODED_SCHEMA)

    class Router:
        def db_for_write(self, model, **hints):
            return (
                "audit_elsewhere"
                if mode == "split" and model is PermissionAuditEvent
                else "default"
            )

        def allow_migrate(self, db, app_label, model_name=None, **hints):
            if mode == "excluded" and (app_label, model_name) == ("rebac", "permissionauditevent"):
                return False
            return None

    with override_settings(DATABASE_ROUTERS=[Router()]):
        issues = checks.run_checks(tags=["rebac"], databases=[])
        assert len([issue for issue in issues if issue.id == "rebac.E030"]) == 3
        assert not [issue for issue in issues if issue.id == "rebac.E029"]
        if mode == "split":
            with pytest.raises(ImproperlyConfigured, match=r"rebac\.E030"):
                write_relationships(
                    [
                        RelationshipTuple(
                            ObjectRef("tree/node", "1"), "viewer", SubjectRef.of("auth/user", "1")
                        )
                    ]
                )
            assert not active_relationship_model().objects.exists()


def test_declared_collation_probe_is_explicit_and_failure_preserves_transaction(monkeypatch):
    install_schema(ENCODED_SCHEMA)
    monkeypatch.setattr(TreeNode._meta.get_field("path"), "db_collation", "missing_tree_collation")
    assert not [issue for issue in check_field_backed_relations() if issue.id == "rebac.E009"]
    assert not [
        issue for issue in check_field_backed_relations(databases=[]) if issue.id == "rebac.E009"
    ]
    with transaction.atomic():
        [error] = [
            issue
            for issue in check_field_backed_relations(databases=["default"])
            if issue.id == "rebac.E009"
        ]
        assert "cannot check lineage encoding collation" in error.msg
        assert not connection.needs_rollback
        assert TreeNode._base_manager.count() == 0


def test_e009_refuses_a_lineage_declared_on_inherited_columns():
    # This child can write its parent's lineage, but cannot declare an ungated
    # lineage of its own over columns stored in that parent table.
    install_schema(
        "definition tree/child {\n"
        ' relation lineage: tree/child // rebac:lineage={"path":"path","parent":"parent"}\n'
        " permission read = lineage\n}"
    )
    assert TreeChild._meta.get_field("path").model is TreeNode
    assert any(
        issue.id == "rebac.E009" and "own table" in issue.msg
        for issue in check_field_backed_relations()
    )


def test_unmodified_deferred_lineage_columns_stay_deferred():
    install_schema(ENCODED_SCHEMA)
    with sudo(reason="deferred lineage fixture"):
        row = TreeNode.objects.create(path="001/")
        loaded = TreeNode.objects.only("name", "space").get(pk=row.pk)
        loaded.name = "renamed"
        loaded.save()
        assert "path" in loaded.get_deferred_fields()
