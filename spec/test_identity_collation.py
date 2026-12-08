"""Wire identities remain distinct through reads, TOUCH, delete and upgrades."""

from copy import copy
from dataclasses import replace

import pytest
from django.apps import apps
from django.core.checks import run_checks
from django.core.management import call_command
from django.db import connection, models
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


def exercise_padded_identities():
    # SpiceDB rejects spaces in ids. This world observes the documented local
    # string-identity contract directly, including cross-spelling denials.
    spellings = ("CaseX", "casex", "CaseX ", "CaseX  ")
    tuples = {
        spelling: RelationshipTuple(
            ObjectRef("spec/item", spelling),
            "viewer",
            SubjectRef.of("spec/person", spelling),
            caveat_name="flag",
            caveat_context={"on": True},
        )
        for spelling in spellings
    }
    allowed = set()

    def observe():
        with library.observation_scope():
            for spelling in spellings:
                actor = SubjectRef.of("spec/person", spelling)
                expected = {spelling} if spelling in allowed else set()
                assert (
                    set(
                        backend().accessible(
                            subject=actor, action="read", resource_type="spec/item"
                        )
                    )
                    == expected
                )
                for resource in spellings:
                    assert backend().has_access(
                        subject=actor, action="read", resource=ObjectRef("spec/item", resource)
                    ) is (spelling == resource and spelling in allowed)
                assert set(
                    backend().lookup_subjects(
                        resource=ObjectRef("spec/item", spelling),
                        action="read",
                        subject_type="spec/person",
                    )
                ) == ({actor} if spelling in allowed else set())

    with security_world(ZED), override_settings(REBAC_AUDIT_ENABLED=True):
        for count, spelling in enumerate(spellings, 1):
            write_relationships([tuples[spelling]])
            allowed.add(spelling)
            assert active_relationship_model().objects.count() == count
            assert PermissionAuditEvent.objects.filter(kind="rel.grant").count() == count
            observe()
        narrowed = replace(tuples["CaseX "], caveat_context={"on": False})
        write_relationships([narrowed])
        allowed.remove("CaseX ")
        assert active_relationship_model().objects.count() == 4
        assert PermissionAuditEvent.objects.filter(kind="rel.grant").count() == 5
        assert (
            PermissionAuditEvent.objects.filter(kind="rel.grant", before__isnull=False).count() == 1
        )
        observe()
        delete_relationship(narrowed)
        assert active_relationship_model().objects.count() == 3
        assert PermissionAuditEvent.objects.filter(kind="rel.revoke").count() == 1
        observe()
        # A repeated exact delete must not revoke another spelling.
        delete_relationship(narrowed)
        assert active_relationship_model().objects.count() == 3
        assert PermissionAuditEvent.objects.filter(kind="rel.revoke").count() == 1
        assert (
            PermissionAuditEvent.objects.filter(kind__in=("rel.grant", "rel.revoke")).count() == 6
        )
        observe()


@pytest.mark.contract("IDENT.case-sensitive", "WRITE.delete-exact", "AUDIT.follows-transaction")
def test_trailing_space_subjects_and_resources():
    exercise_padded_identities()


@pytest.mark.contract("SCHEMA.E025", "IDENT.case-sensitive", "SCHEMA.checks-pending-migrations")
@pytest.mark.django_db(transaction=True, databases="__all__")
@pytest.mark.parametrize("old_collation", ["utf8mb4_unicode_ci", "utf8mb4_bin"])
def test_identity_collation_upgrade_and_check(old_collation, record_property, monkeypatch):
    """A checks-enabled upgrade repairs CI and PAD SPACE stores; no DDL elsewhere."""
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
    owned_names = {name.lower() for name in owned}

    class AppMigrations:
        def allow_migrate(self, db, app_label, model_name=None, **hints):
            if app_label == "rebac":
                return model_name not in owned_names
            return None

    class ExternalMigrations:
        def allow_migrate(self, db, app_label, model_name=None, **hints):
            if app_label == "rebac":
                return model_name is not None
            return None

    class UnrelatedDatabase(ExternalMigrations):
        def db_for_read(self, model, **hints):
            if model._meta.model_name in owned_names:
                return "not_used"
            return None

        db_for_write = db_for_read

    def errors(databases=("default",)):
        return [
            issue
            for issue in run_checks(tags=["rebac"], databases=databases)
            if issue.id == "rebac.E025"
        ]

    ddl = []
    repair_pending = False

    def record(execute, sql, params, many, context):
        if sql.lstrip().split()[0] in {"ALTER", "CREATE", "DROP"}:
            ddl.append(sql)
        return execute(sql, params, many, context)

    try:
        executor = MigrationExecutor(connection)
        state_before = executor.loader.project_state(before)
        executor.migrate(before)
        if connection.vendor == "mysql":
            repair_pending = True
            with connection.schema_editor() as editor:
                for name, columns in owned.items():
                    model = apps.get_model("rebac", name)
                    for column in columns:
                        binary = copy(model._meta.get_field(column))
                        binary.db_collation = (
                            "utf8mb4_nopad_bin"
                            if connection.mysql_is_mariadb
                            else "utf8mb4_0900_bin"
                        )
                        old = copy(binary)
                        old.db_collation = old_collation
                        editor.alter_field(model, binary, old)
            assert not errors()  # Pending 0014 can repair this alias.
            with override_settings(DATABASE_ROUTERS=[ExternalMigrations()]):
                issues = errors()
                assert len(issues) == 10
                assert len(errors(None)) == 10  # Routed aliases without --database.
                assert all("NO PAD binary" in issue.msg for issue in issues)
                assert all("Migrations cannot reach this alias" in issue.hint for issue in issues)
                assert all(issue.hint.count("ALTER TABLE") == 3 for issue in issues)
                assert all("check --database default" in issue.hint for issue in issues)
                assert all("manage.py migrate" not in issue.hint for issue in issues)
                # RunPython uses the app rule even though model rules allow it.
                with connection.execute_wrapper(record):
                    MigrationExecutor(connection).migrate(after)
                assert ddl == []
                assert len(errors()) == 10
            # An applied migration never excuses unsafe columns.
            issues = errors()
            assert len(issues) == 10
            assert all("0014 is already recorded" in issue.hint for issue in issues)
            assert all(old_collation in issue.msg for issue in issues)
            with override_settings(DATABASE_ROUTERS=[UnrelatedDatabase()]):
                assert not errors()  # Ignore stale tables on an unrelated alias.
            MigrationExecutor(connection).migrate(before)
        # The app rule allows repair even when model-level rules deny it.
        with override_settings(DATABASE_ROUTERS=[AppMigrations()]):
            assert not errors()
            with monkeypatch.context() as fixture:
                if not connection.features.supports_on_delete_db_default:
                    # As in the schema-repair spec, give the unrelated negative
                    # write-gate fixture a valid declaration for startup checks.
                    field = apps.get_model("spec_app", "WriteDBPost")._meta.get_field("defaulted")
                    fixture.setattr(field.remote_field, "on_delete", models.DB_SET_NULL)
                with connection.execute_wrapper(record):
                    call_command(
                        "migrate", "rebac", database="default", skip_checks=False, verbosity=0
                    )
        assert not errors()
        repair_pending = False
        state = MigrationExecutor(connection).loader.project_state(after)
        assert state.models == state_before.models
        call_command("makemigrations", "rebac", "--check", "--dry-run", verbosity=0)
        if connection.vendor == "mysql":
            assert len(ddl) == 3
            assert sorted(sql.count("MODIFY") for sql in ddl) == [2, 2, 6]
            record_property("spec.identity_upgrade_ddl", ddl)
        else:
            assert ddl == []
            record_property("spec.identity_upgrade_ddl", "no DDL; model state unchanged")
        exercise_padded_identities()
    finally:
        if repair_pending:
            MigrationExecutor(connection).migrate(before)
        MigrationExecutor(connection).migrate(after)
