"""Relations cannot redefine built-in subject references in expressions."""

from io import StringIO

import pytest
from authzed.api import v1
from django.apps import apps
from django.core import checks
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db.migrations.state import ProjectState

from rebac import ObjectRef, SchemaError, SubjectRef, backend
from rebac.backends import reset_backend
from rebac.models import SchemaRelation
from rebac.schema import parse_zed, validate_schema
from rebac.testing import install_schema
from spec.surfaces.spicedb import SpiceDB

pytestmark = [
    pytest.mark.django_db(transaction=True, databases="__all__"),
    pytest.mark.spicedb,
    pytest.mark.contract("SCHEMA.builtin-names"),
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
        issues = checks.run_checks(tags=["rebac"])
        assert any(issue.id == "rebac.E029" and reason in issue.msg for issue in issues), issues
        assert not (tmp_path / "effective.zed").exists()
    finally:
        reset_backend()


@pytest.mark.parametrize("name", ("anonymous", "authenticated"))
def test_stored_builtin_relation_refused_on_upgrade(tmp_path, monkeypatch, name):
    source = tmp_path / "permissions.zed"
    source.write_text(policy("viewer"))
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    reason = f"relation '{name}' collides with a reserved built-in subject reference"
    try:
        call_command("rebac", "sync", stdout=StringIO(), stderr=StringIO())
        # Today's owning ORM gate refuses the change and keeps the valid row.
        with pytest.raises(SchemaError, match=reason):
            SchemaRelation.objects.filter(name="viewer").update(name=name)
        assert SchemaRelation.objects.filter(name="viewer").exists()
        # A historical model represents a policy already stored before upgrade.
        historical = ProjectState.from_apps(apps).apps.get_model("rebac", "SchemaRelation")
        historical.objects.filter(name="viewer").update(name=name)
        reset_backend()
        with pytest.raises(SchemaError, match=reason):
            backend().check_access(
                subject=SubjectRef.of("person", "reader"),
                action="read",
                resource=ObjectRef("document", "one"),
            )
        issues = checks.run_checks(tags=["rebac"])
        assert any(issue.id == "rebac.E029" and reason in issue.msg for issue in issues), issues
        call_command(
            "rebac", "sync", force_overwrite=True, yes=True, stdout=StringIO(), stderr=StringIO()
        )
        reset_backend()
        assert (
            not backend()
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
