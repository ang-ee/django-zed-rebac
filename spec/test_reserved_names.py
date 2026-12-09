"""Relations cannot redefine built-in subject references in expressions."""

from io import StringIO

import pytest
from authzed.api import v1
from django.apps import apps
from django.core import checks
from django.core.management import call_command
from django.core.management.base import CommandError, SystemCheckError
from django.db.migrations.state import ProjectState

from rebac import ObjectRef, SchemaError, SubjectRef, app_settings, backend
from rebac.backends import reset_backend
from rebac.models import (
    Relationship,
    RelationshipRegistry,
    SchemaDefinition,
    SchemaPermission,
    SchemaRelation,
)
from rebac.schema import parse_zed, validate_schema
from rebac.testing import install_schema
from spec.surfaces.spicedb import SpiceDB

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.spicedb,
    pytest.mark.contract("SCHEMA.builtin-names"),
    pytest.mark.usefixtures("supported_startup_models"),
]


def policy(name):
    return f"""// @rebac_package: spec.app
// @rebac_package_version: 1.0.0
// @rebac_schema_revision: 1
definition person {{}}
definition document {{
    relation {name}: person
    permission read = {name}
}}
"""


@pytest.mark.parametrize("name", ("anonymous", "authenticated"))
def test_builtin_relation_refused_at_every_admission(oracle_channel, tmp_path, monkeypatch, name):
    text = policy(name)
    reason = f"relation '{name}' collides with a reserved built-in subject reference"
    # This restriction belongs to the local actor-test semantics; SpiceDB has
    # ordinary relations under these names and accepts the independently written text.
    oracle = SpiceDB(oracle_channel)
    oracle.schema.WriteSchema(v1.WriteSchemaRequest(schema=text), **oracle.rpc)
    errors = validate_schema(parse_zed(text))
    assert any(reason in error and f"document#{name}" in error for error in errors), errors
    try:
        with pytest.raises(SchemaError, match=reason):
            install_schema(text)
        source = tmp_path / "permissions.zed"
        source.write_text(text)
        monkeypatch.setattr(
            apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False
        )
        for command in ("check", "sync", "build-zed"):
            output = StringIO()
            options = {"out": str(tmp_path / "effective.zed")} if command == "build-zed" else {}
            with pytest.raises(CommandError) as refusal:
                call_command("rebac", command, stdout=output, stderr=output, **options)
            assert reason in output.getvalue() + str(refusal.value)
        issues = checks.run_checks(tags=["rebac"], databases=["default"])
        assert any(issue.id == "rebac.E029" and reason in issue.msg for issue in issues), issues
        assert not (tmp_path / "effective.zed").exists()
    finally:
        reset_backend()


@pytest.mark.parametrize("name", ("anonymous", "authenticated"))
@pytest.mark.contract("SCHEMA.storage-layout-data", "WRITE.migrate-storage", "SCHEMA.E016")
def test_stored_builtin_relation_reports_error_but_remains_loadable(tmp_path, monkeypatch, name):
    source = tmp_path / "permissions.zed"
    source.write_text(policy("viewer"))
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    reason = f"relation '{name}' collides with a reserved built-in subject reference"
    try:
        call_command("rebac", "sync", stdout=StringIO(), stderr=StringIO())
        with pytest.raises(SchemaError, match=reason):
            SchemaRelation.objects.filter(name="viewer").update(name=name)
        assert SchemaRelation.objects.filter(name="viewer").exists()
        definition = SchemaDefinition.objects.get(resource_type="document")
        with pytest.raises(SchemaError, match=reason):
            SchemaRelation.objects.create(
                definition=definition, name=name, allowed_subjects=[{"type": "person"}]
            )
        historical = ProjectState.from_apps(apps).apps
        historical.get_model("rebac", "SchemaRelation").objects.create(
            definition_id=definition.pk, name=name, allowed_subjects=[{"type": "person"}]
        )
        historical.get_model("rebac", "SchemaPermission").objects.filter(name="read").update(
            expression=name
        )
        reset_backend()

        def decision():
            return (
                backend()
                .check_access(
                    subject=SubjectRef.of("person", "reader"),
                    action="read",
                    resource=ObjectRef("document", "one"),
                )
                .allowed
            )

        assert decision() == (name == "authenticated")
        # A legacy collision is not permission to publish an uncompileable edit.
        permission = SchemaPermission.objects.get(definition=definition, name="read")
        permission.expression = "viewer - read"
        with pytest.raises(SchemaError, match=r"rebac\.E016"):
            permission.save()
        permission.refresh_from_db()
        assert permission.expression == name
        assert decision() == (name == "authenticated")
        other_builtin = "authenticated" if name == "anonymous" else "anonymous"
        with pytest.raises(SchemaError, match=f"relation '{other_builtin}' collides"):
            SchemaRelation.objects.create(
                definition=definition, name=other_builtin, allowed_subjects=[{"type": "person"}]
            )
        assert not SchemaRelation.objects.filter(name=other_builtin).exists()
        # A sound edit remains possible without first deleting the legacy row.
        permission.expression = f"{name} + viewer"
        permission.save()
        permission.refresh_from_db()
        assert permission.expression == f"{name} + viewer"
        permission.expression = name
        permission.save()
        issues = checks.run_checks(tags=["rebac"], databases=["default"])
        [error] = [issue for issue in issues if issue.id == "rebac.E029" and reason in issue.msg]
        assert "sync --force-overwrite --yes" in error.hint
        assert "unmanaged relations and permissions" in error.hint
        call_command("rebac", "sync", skip_checks=False, stdout=StringIO(), stderr=StringIO())
        assert SchemaRelation.objects.filter(
            name=name
        ).exists()  # Plain sync preserves the admin row.
        reset_backend()
        assert decision() == (name == "authenticated")

        configured = app_settings.REBAC_LOCAL_BACKEND_STORAGE
        alternate = RelationshipRegistry if configured == "denormalized" else Relationship
        alternate.objects.create(
            resource_type="document",
            resource_id="one",
            relation="viewer",
            subject_type="person",
            subject_id="someone",
        )
        with pytest.raises(SystemCheckError, match=r"rebac\.E031"):
            call_command("rebac", "sync", skip_checks=False, stdout=StringIO(), stderr=StringIO())
        # The copy needs no schema: both diagnostics are bracketed, while all
        # unrelated checks still run. Policy repair then succeeds normally.
        call_command(
            "rebac",
            "migrate-storage",
            "--to",
            configured,
            skip_checks=False,
            stdout=StringIO(),
            stderr=StringIO(),
        )
        call_command(
            "rebac",
            "sync",
            force_overwrite=True,
            yes=True,
            skip_checks=False,
            stdout=StringIO(),
            stderr=StringIO(),
        )
        reset_backend()
        assert not SchemaRelation.objects.filter(name=name).exists()
        assert not decision()
        assert not [
            issue
            for issue in checks.run_checks(tags=["rebac"], databases=["default"])
            if issue.id in {"rebac.E029", "rebac.E031"}
        ]
    finally:
        reset_backend()


@pytest.mark.contract("SCHEMA.E016", "SCHEMA.database-only-checks", "WRITE.migrate-storage")
def test_stored_compile_error_does_not_block_repair_commands(tmp_path, monkeypatch):
    source = tmp_path / "permissions.zed"
    source.write_text(policy("viewer"))
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    try:
        call_command("rebac", "sync", skip_checks=False, stdout=StringIO(), stderr=StringIO())
        historical = ProjectState.from_apps(apps).apps.get_model("rebac", "SchemaPermission")
        historical.objects.filter(name="read").update(expression="viewer - read")
        reset_backend()
        with pytest.raises(SystemCheckError, match=r"rebac\.E016"):
            call_command("rebac", "check", skip_checks=False, stdout=StringIO(), stderr=StringIO())

        configured = app_settings.REBAC_LOCAL_BACKEND_STORAGE
        destination, other = (
            (Relationship, RelationshipRegistry)
            if configured == "denormalized"
            else (RelationshipRegistry, Relationship)
        )
        other.objects.create(
            resource_type="document",
            resource_id="one",
            relation="viewer",
            subject_type="person",
            subject_id="reader",
        )
        call_command(
            "rebac",
            "migrate-storage",
            "--to",
            configured,
            skip_checks=False,
            stdout=StringIO(),
            stderr=StringIO(),
        )
        assert destination.objects.count() == other.objects.count() == 1
        # Copying defers E016 only for its own lifetime, without changing policy.
        assert any(
            issue.id == "rebac.E016"
            for issue in checks.run_checks(tags=["rebac"], databases=["default"])
        )
        call_command(
            "rebac",
            "sync",
            "--force-overwrite",
            "--yes",
            skip_checks=False,
            stdout=StringIO(),
            stderr=StringIO(),
        )
        reset_backend()
        assert not any(
            issue.id == "rebac.E016"
            for issue in checks.run_checks(tags=["rebac"], databases=["default"])
        )
        assert (
            backend()
            .check_access(
                subject=SubjectRef.of("person", "reader"),
                action="read",
                resource=ObjectRef("document", "one"),
            )
            .allowed
        )
    finally:
        reset_backend()


@pytest.mark.parametrize("name", ("anonymous", "authenticated"))
def test_builtin_expression_without_colliding_relation_remains_valid(name):
    text = f"definition document {{ permission read = {name} }}"
    assert validate_schema(parse_zed(text)) == []
    try:
        local = install_schema(text)
        assert local.check_access(
            subject=SubjectRef.of("person", "reader"),
            action="read",
            resource=ObjectRef("document", "one"),
        ).allowed == (name == "authenticated")
    finally:
        reset_backend()
