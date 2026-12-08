"""Wire identities remain distinct through reads, TOUCH, delete and upgrades."""

from copy import copy
from dataclasses import replace

import pytest
from django.apps import apps
from django.core.checks import run_checks
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import override_settings

from rebac import (
    ObjectRef,
    RelationshipTuple,
    SubjectRef,
    backend,
    delete_relationship,
    write_relationships,
)
from rebac.models import PermissionAuditEvent, active_relationship_model
from spec.scenarios.review import FLAG, edge, subject, world
from spec.security import security_world
from spec.surfaces import library
from spec.surfaces.spicedb import SpiceDB

pytestmark = pytest.mark.django_db(transaction=True)
ZED = (
    FLAG
    + """
definition spec/person {}
definition spec/item {
    relation viewer: spec/person with flag
    permission read = viewer
}
"""
)


def tuple_for(fact):
    return RelationshipTuple(
        ObjectRef(fact.type, fact.id),
        fact.relation,
        SubjectRef.of(fact.subject.type, fact.subject.id, fact.subject.relation),
        caveat_name=fact.caveat,
        caveat_context=dict(fact.context),
    )


@pytest.mark.spicedb
@pytest.mark.contract("IDENT.case-sensitive", "WRITE.delete-exact", "AUDIT.follows-transaction")
def test_case_variant_subjects_and_resources(oracle_channel):
    upper = edge("spec/item:CaseX#viewer@spec/person:CaseX", caveat="flag", context=(("on", True),))
    lower = edge("spec/item:casex#viewer@spec/person:casex", caveat="flag", context=(("on", True),))
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(world(ZED, [upper]))

    def compare():
        with library.observation_scope():
            for spelling in ("CaseX", "casex"):
                actor = subject(f"spec/person:{spelling}")
                assert set(
                    backend().accessible(
                        subject=SubjectRef.of(actor.type, actor.id),
                        action="read",
                        resource_type="spec/item",
                    )
                ) == oracle.resources(actor, "read", "spec/item")
                for resource in ("CaseX", "casex"):
                    assert library.decision(
                        actor, "read", "spec/item", resource
                    ) == oracle.decision(actor, "read", "spec/item", resource)
                assert library.subjects(
                    "read", "spec/item", spelling, "spec/person"
                ) == oracle.subjects("read", "spec/item", spelling, "spec/person")

    with security_world(ZED), override_settings(REBAC_AUDIT_ENABLED=True):
        write_relationships([tuple_for(upper)])
        compare()
        write_relationships([tuple_for(lower)])
        oracle.write([lower])
        assert active_relationship_model().objects.count() == 2
        assert PermissionAuditEvent.objects.filter(kind="rel.grant").count() == 2
        compare()
        narrowed = replace(lower, context=(("on", False),))
        write_relationships([tuple_for(narrowed)])
        oracle.write([narrowed])
        assert active_relationship_model().objects.count() == 2
        assert PermissionAuditEvent.objects.filter(kind="rel.grant").count() == 3
        assert (
            PermissionAuditEvent.objects.filter(kind="rel.grant", before__isnull=False).count() == 1
        )
        compare()
        delete_relationship(tuple_for(narrowed))
        oracle.write([narrowed], operation="DELETE")
        assert active_relationship_model().objects.count() == 1
        assert PermissionAuditEvent.objects.filter(kind="rel.revoke").count() == 1
        compare()


@pytest.mark.contract("SCHEMA.E025", "IDENT.case-sensitive")
def test_identity_collation_upgrade_and_check():
    """The real migration repairs old MySQL columns, with no DDL elsewhere."""
    owned = {
        "Relationship": (
            "resource_type",
            "resource_id",
            "relation",
            "subject_type",
            "subject_id",
            "optional_subject_relation",
        ),
        "RelationshipRegistry": ("relation", "optional_subject_relation"),
        "RebacResource": ("resource_type", "resource_id"),
    }
    before = [("rebac", "0013_relationship_capture_indexes")]
    after = [("rebac", "0014_mysql_identity_collations")]

    def errors():
        return [
            issue
            for issue in run_checks(tags=["rebac"], databases=["default"])
            if issue.id == "rebac.E025"
        ]

    ddl = []

    def record(execute, sql, params, many, context):
        if sql.lstrip().split()[0] in {"ALTER", "CREATE", "DROP"}:
            ddl.append(sql)
        return execute(sql, params, many, context)

    try:
        MigrationExecutor(connection).migrate(before)
        if connection.vendor == "mysql":
            with connection.schema_editor() as editor:
                for name, columns in owned.items():
                    model = apps.get_model("rebac", name)
                    for column in columns:
                        binary = copy(model._meta.get_field(column))
                        binary.db_collation = "utf8mb4_bin"
                        insensitive = copy(binary)
                        insensitive.db_collation = "utf8mb4_unicode_ci"
                        editor.alter_field(model, binary, insensitive)

            class ExternalMigrations:
                def allow_migrate(self, db, app_label, **hints):
                    return False

            # Existing tables are still read by the engine when a project
            # delegates migrations elsewhere; that must not silence E025.
            with override_settings(DATABASE_ROUTERS=[ExternalMigrations()]):
                issues = errors()
            assert len(issues) == 10
            assert all("0014_mysql_identity_collations" in issue.hint for issue in issues)
            assert all("check --database default" in issue.hint for issue in issues)
        with connection.execute_wrapper(record):
            executor = MigrationExecutor(connection)
            state = executor.migrate(after)
        assert not errors()
        for name, columns in owned.items():
            model = state.apps.get_model("rebac", name)
            assert all(model._meta.get_field(column).db_collation is None for column in columns)
        if connection.vendor == "mysql":
            assert len(ddl) >= 10
        else:
            assert ddl == []
    finally:
        MigrationExecutor(connection).migrate(after)
