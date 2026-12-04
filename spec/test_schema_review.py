"""Schema admission and the public upgrade/repair commands."""

from io import StringIO
from time import monotonic

import pytest
from authzed.api import v1
from django.apps import apps
from django.core import checks
from django.core.management import call_command
from django.core.management.base import SystemCheckError
from django.db.migrations.state import ProjectState

from rebac import (
    ObjectRef,
    RelationshipTuple,
    SchemaError,
    SubjectRef,
    backend,
    write_relationships,
)
from rebac.backends import reset_backend
from rebac.schema import parse_zed, validate_schema
from spec.scenarios.library import materialize
from spec.scenarios.review import FUTURE, PAST, edge, subject, world
from spec.surfaces import library
from spec.surfaces.spicedb import SpiceDB

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.spicedb]


@pytest.mark.contract(
    "SCHEMA.checks-pending-migrations",
    "SCHEMA.sync-applies-declaration",
    "SCHEMA.undefined-reference",
)
@pytest.mark.django_db(transaction=True, databases="__all__")
def test_stored_schema_check_and_repair(tmp_path, monkeypatch, oracle_channel):
    source = tmp_path / "permissions.zed"
    original = """// @rebac_package: spec.app
// @rebac_package_version: 1.0.0
// @rebac_schema_revision: 1
definition auth/user {}
definition spec/doc {
    relation reader: auth/user
    permission read = reader
}
"""
    source.write_text(original)
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    try:
        call_command("rebac", "sync", skip_checks=False, stdout=StringIO(), stderr=StringIO())
        # A historical Django model has the persisted columns, without today's
        # runtime write validation. This represents data written before upgrading;
        # no library implementation, patches or SQL participate in observations.
        historical = ProjectState.from_apps(apps).apps.get_model("rebac", "SchemaDefinition")
        historical.objects.filter(resource_type="auth/user").delete()
        reset_backend()
        with pytest.raises(SchemaError, match="undefined subject type"):
            backend().check_access(
                subject=SubjectRef.of("auth/user", "1"),
                action="read",
                resource=ObjectRef("spec/doc", "1"),
            )
        with pytest.raises(SystemCheckError) as refusal:
            call_command("check", tags=["rebac"], stdout=StringIO(), stderr=StringIO())
        assert str(refusal.value).count("rebac.E029") == 1
        assert "undefined subject type" in str(refusal.value)
        assert "rebac sync" in str(refusal.value)
        source.write_text(
            original.replace("revision: 1", "revision: 2").replace(
                "reader: auth/user", "reader: auth/user | auth/user:*"
            )
        )

        # Other checks still block repair, even though stored E029 is deferred.
        @checks.register("rebac")
        def unrelated_check(app_configs, **kwargs):
            return [checks.Error("unrelated configuration error", id="spec.E001")]

        try:
            with pytest.raises(SystemCheckError, match=r"spec\.E001"):
                call_command(
                    "rebac", "sync", skip_checks=False, stdout=StringIO(), stderr=StringIO()
                )
        finally:
            checks.registry.registry.registered_checks.remove(unrelated_check)
        call_command("rebac", "sync", skip_checks=False, stdout=StringIO(), stderr=StringIO())
        reset_backend()
        call_command("check", tags=["rebac"], stdout=StringIO(), stderr=StringIO())
        oracle = SpiceDB(oracle_channel)
        oracle.materialize(world(source.read_text(), [edge("spec/doc:1#reader@auth/user:1")]))
        write_relationships(
            [
                RelationshipTuple(
                    ObjectRef("spec/doc", "1"), "reader", SubjectRef.of("auth/user", "1")
                )
            ]
        )
        assert library.decision(subject("auth/user:1"), "read", "spec/doc", "1") == oracle.decision(
            subject("auth/user:1"), "read", "spec/doc", "1"
        )
    finally:
        reset_backend()
        call_command("flush", interactive=False, verbosity=0)


@pytest.mark.contract(
    "SCHEMA.spicedb-accepts-same", "SEM.expiration-absent", "SEM.expiration-future"
)
def test_expiration_before_union(oracle_channel):
    scenario = world(
        """
    use expiration
    definition auth/user {}
    definition spec/doc {
        relation viewer: auth/user with expiration | auth/user
        permission read = viewer
    }
    """,
        [
            edge("spec/doc:1#viewer@auth/user:1", expires_at=PAST),
            edge("spec/doc:2#viewer@auth/user:1", expires_at=FUTURE),
            edge("spec/doc:3#viewer@auth/user:1"),
        ],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope():
        for id_ in ("1", "2", "3"):
            assert library.decision(
                subject("auth/user:1"), "read", "spec/doc", id_
            ) == oracle.decision(subject("auth/user:1"), "read", "spec/doc", id_)


@pytest.mark.slow
@pytest.mark.contract("SCHEMA.spicedb-accepts-same", "SEM.wildcard-through-subject-set")
def test_schema_diamond_budget(oracle_channel):
    relations = []
    for level in range(22):
        for side in range(2):
            allowed = (
                "auth/user"
                if level == 21
                else f"spec/group#r{level + 1}a | spec/group#r{level + 1}b"
            )
            relations.append(f"relation r{level}{'ab'[side]}: {allowed}")
    text = (
        "definition auth/user {}\ndefinition spec/group {\n"
        + "\n".join(relations)
        + "\n}\ndefinition spec/doc {\nrelation reader: spec/group#r0a\n}"
    )
    oracle = SpiceDB(oracle_channel)
    oracle.schema.WriteSchema(v1.WriteSchemaRequest(schema=text), **oracle.rpc)
    schema = parse_zed(text)
    start = monotonic()
    assert validate_schema(schema) == []
    assert monotonic() - start < 3, "wildcard reach must memoize nodes, not visit every path"


@pytest.mark.contract("SCHEMA.spicedb-accepts-same")
def test_readme_quickstart(oracle_channel):
    from pathlib import Path

    text = Path("README.md").read_text().split("```zed\n", 1)[1].split("```", 1)[0]
    oracle = SpiceDB(oracle_channel)
    oracle.schema.WriteSchema(v1.WriteSchemaRequest(schema=text), **oracle.rpc)
    assert validate_schema(parse_zed(text)) == []
