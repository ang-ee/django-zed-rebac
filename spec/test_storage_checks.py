"""Startup diagnoses stored grants in the wrong layout without blocking repairs."""

from io import StringIO

import pytest
from django.apps import apps
from django.core import checks
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, OperationalError, connection, connections
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder
from django.db.migrations.state import ProjectState
from django.db.models import CheckConstraint, Q
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from rebac import (
    ObjectRef,
    RelationshipTuple,
    SubjectRef,
    app_settings,
    backend,
    delete_relationship,
    write_relationships,
)
from rebac.backends import LocalBackend, reset_backend
from rebac.memberships import grant
from rebac.models import PermissionAuditEvent, RebacResource, Relationship, RelationshipRegistry
from rebac.roles import grant as grant_role
from rebac.schema import parse_zed
from rebac.testing import install_schema
from spec.databases import route_to

pytestmark = [
    pytest.mark.django_db(transaction=True, databases="__all__"),
    pytest.mark.contract("SCHEMA.storage-layout-data", "SCHEMA.W005"),
    pytest.mark.usefixtures("supported_startup_models"),
]
TABLES = {"denormalized": Relationship, "registry": RelationshipRegistry}


def seed(layout, using="default", *, subject="1", relation="viewer"):
    # Historical models represent rows present before the guarded process starts.
    historical = ProjectState.from_apps(apps).apps
    values = dict(relation=relation, optional_subject_relation="")
    if layout == "registry":
        resources = historical.get_model("rebac", "RebacResource").objects.using(using)
        resource, _ = resources.get_or_create(resource_type="spec/doc", resource_id="1")
        actor, _ = resources.get_or_create(resource_type="auth/user", resource_id=subject)
        values.update(resource_fk_id=resource.pk, subject_fk_id=actor.pk)
    else:
        values.update(
            resource_type="spec/doc", resource_id="1", subject_type="auth/user", subject_id=subject
        )
    historical.get_model("rebac", TABLES[layout].__name__).objects.using(using).create(**values)


@pytest.fixture(autouse=True)
def fresh_backend():
    reset_backend()
    yield
    reset_backend()


def diagnostics(databases=("default",)):
    return [
        issue
        for issue in checks.run_checks(tags=["rebac"], databases=databases)
        if issue.id in {"rebac.E031", "rebac.W005", "rebac.W022"}
    ]


def table_queries(captured):
    quote = captured.connection.ops.quote_name
    return [
        query["sql"]
        for query in captured
        if any(f"FROM {quote(model._meta.db_table)}" in query["sql"] for model in TABLES.values())
        # E025 separately inspects MySQL column collations over an empty queryset.
        and "COLLATION(" not in query["sql"]
    ]


@pytest.mark.parametrize("configured", TABLES)
@pytest.mark.parametrize("population", ("empty", "selected", "alternate", "both"))
def test_storage_population_diagnostic(configured, population):
    alternate = "registry" if configured == "denormalized" else "denormalized"
    if population in {"selected", "both"}:
        seed(configured)
    if population in {"alternate", "both"}:
        seed(alternate)
    with (
        override_settings(REBAC_LOCAL_BACKEND_STORAGE=configured),
        CaptureQueriesContext(connection) as queries,
    ):
        issues = diagnostics()
    assert any(issue.id == "rebac.W005" for issue in issues) == (configured == "registry")
    if configured == "registry":
        [warning] = [issue for issue in issues if issue.id == "rebac.W005"]
        assert "1.0" in warning.msg
        assert "rebac migrate-storage --to denormalized" in warning.hint
    data_issues = [issue for issue in issues if issue.id != "rebac.W005"]
    if population == "alternate":
        [error] = data_issues
        assert error.id == "rebac.E031" and error.level == checks.ERROR
        assert (
            "'default'" in error.msg
            and f"{configured} (" in error.msg
            and "has 0 relationship rows" in error.msg
        )
        assert f"{alternate} (" in error.msg and "has at least 1 relationship row" in error.msg
        assert f"REBAC_LOCAL_BACKEND_STORAGE={alternate!r}" in error.hint
        assert f"rebac migrate-storage --to {configured}" in error.hint
    elif population == "both":
        [warning] = data_issues
        assert warning.id == "rebac.W022" and warning.level == checks.WARNING
        assert warning.msg.count("at least 1") == 2
    else:
        assert not data_issues
    probes = table_queries(queries)
    assert len(probes) == 2
    assert all("LIMIT 1" in sql and "COUNT(" not in sql for sql in probes)
    if population in {"empty", "selected"}:
        # E025 reads the applied 0014 marker; storage adds no migration-loader I/O.
        assert sum("django_migrations" in query["sql"] for query in queries) == (
            1 if connection.vendor == "mysql" else 0
        )
    if population == "both":
        assert "stale or partial" in warning.msg
        assert "--replace" in warning.hint and ".all().delete()" in warning.hint


def test_pending_rebac_migration_defers_diagnostic_after_probing():
    seed("registry")
    recorder = MigrationRecorder(connection)
    [target] = MigrationLoader(connection).graph.leaf_nodes("rebac")
    recorder.record_unapplied(*target)
    try:
        with (
            override_settings(REBAC_LOCAL_BACKEND_STORAGE="denormalized"),
            CaptureQueriesContext(connection) as queries,
        ):
            assert not diagnostics()
        assert len(table_queries(queries)) == 2
    finally:
        recorder.record_applied(*target)


def test_missing_table_defers_diagnostic():
    seed("registry")
    original = Relationship._meta.db_table
    renamed = f"{original}_s0_hidden"
    with connection.schema_editor() as editor:
        editor.alter_db_table(Relationship, original, renamed)
    try:
        with override_settings(REBAC_LOCAL_BACKEND_STORAGE="denormalized"):
            assert not diagnostics()
    finally:
        with connection.schema_editor() as editor:
            editor.alter_db_table(Relationship, renamed, original)


class RebacAliasRouter:
    def __init__(self, allowed):
        self.allowed = allowed

    def allow_migrate(self, db, app_label, **hints):
        return db == self.allowed if app_label == "rebac" else None


@pytest.mark.second_database
def test_only_selected_migratable_or_routed_aliases_are_probed():
    seed("registry", "second")
    with override_settings(
        REBAC_LOCAL_BACKEND_STORAGE="denormalized", DATABASE_ROUTERS=[RebacAliasRouter("second")]
    ):
        assert not diagnostics()  # The runtime routes to default, not second.
        assert not diagnostics([])
        assert not diagnostics(["default"])
        [error] = diagnostics(["second"])
        assert error.id == "rebac.E031" and "'second'" in error.msg
        assert "--database second" in error.hint
    with (
        override_settings(
            REBAC_LOCAL_BACKEND_STORAGE="denormalized",
            DATABASE_ROUTERS=[RebacAliasRouter("default")],
        ),
        CaptureQueriesContext(connections["second"]) as queries,
    ):
        assert not diagnostics(["second"])
    assert not queries
    with override_settings(REBAC_LOCAL_BACKEND_STORAGE="denormalized"), route_to("second"):
        [error] = diagnostics(["second"])
        assert error.id == "rebac.E031" and "'second'" in error.msg


@pytest.mark.second_database
def test_unreachable_alias_is_skipped(monkeypatch):
    def unavailable():
        raise OperationalError("unreachable test alias")

    monkeypatch.setattr(connections["second"], "ensure_connection", unavailable)
    with override_settings(REBAC_LOCAL_BACKEND_STORAGE="denormalized"):
        assert not diagnostics(["second"])


@pytest.mark.parametrize("configured", TABLES)
def test_migration_repairs_mismatch_with_startup_checks_enabled(configured):
    seed("registry" if configured == "denormalized" else "denormalized")
    with override_settings(REBAC_LOCAL_BACKEND_STORAGE=configured):
        assert any(issue.id == "rebac.E031" for issue in diagnostics())
        call_command(
            "rebac",
            "migrate-storage",
            "--to",
            configured,
            skip_checks=False,
            stdout=StringIO(),
            stderr=StringIO(),
        )
        assert TABLES[configured].objects.count() == 1
        assert not any(issue.id == "rebac.E031" for issue in diagnostics())
        assert any(issue.id == "rebac.W022" for issue in diagnostics())


POLICY = """// @rebac_package: spec.app
// @rebac_package_version: 1.0.0
// @rebac_schema_revision: 1
definition person {}
definition storage/role {
    relation member: person
    permission read = member
}
"""


def tuple_for(person):
    return RelationshipTuple(
        ObjectRef("storage/role", "readers"), "member", SubjectRef.of("person", person)
    )


@pytest.mark.parametrize(
    "surface", ("public", "backend", "membership", "role", "command", "save", "bulk")
)
def test_unchecked_provision_cannot_disarm_storage_error(tmp_path, monkeypatch, surface):
    configured = app_settings.REBAC_LOCAL_BACKEND_STORAGE
    previous = "registry" if configured == "denormalized" else "denormalized"
    source = tmp_path / "permissions.zed"
    source.write_text(POLICY)
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    with override_settings(REBAC_LOCAL_BACKEND_STORAGE=previous):
        install_schema(POLICY)
        write_relationships([tuple_for("1"), tuple_for("2")])
        resource = RebacResource.upsert_ref("storage/role", "readers")
        actor = RebacResource.upsert_ref("person", "1")
    with override_settings(REBAC_LOCAL_BACKEND_STORAGE=configured):
        call_command("migrate", skip_checks=True, verbosity=0, stdout=StringIO())
        call_command("rebac", "sync", skip_checks=True, stdout=StringIO(), stderr=StringIO())
        before_audit = PermissionAuditEvent.objects.count()
        before_refs = RebacResource.objects.count()
        model = TABLES[configured]
        values = (
            dict(resource_fk=resource, subject_fk=actor)
            if configured == "registry"
            else dict(
                resource_type="storage/role",
                resource_id="readers",
                subject_type="person",
                subject_id="1",
            )
        )
        for _attempt in range(2):  # A refusal must never populate the success cache.
            with pytest.raises(ImproperlyConfigured, match=r"rebac\.E031") as refusal:
                if surface == "public":
                    write_relationships([tuple_for("1"), tuple_for("2")])
                elif surface == "backend":
                    backend().write_relationships([tuple_for("1")])
                elif surface == "membership":
                    grant(
                        subject=SubjectRef.of("person", "1"),
                        container=ObjectRef("storage/role", "readers"),
                    )
                elif surface == "role":
                    grant_role(actor=SubjectRef.of("person", "1"), role="storage/role:readers")
                elif surface == "command":
                    call_command(
                        "rebac", "grant", "storage/role:readers", "person:1", skip_checks=True
                    )
                elif surface == "save":
                    model.objects.create(relation="member", **values)
                else:
                    model.objects.bulk_create([model(relation="member", **values)])
            assert "--database default" in str(refusal.value)
            assert "Copy before provisioning grants" in str(refusal.value)
            assert model.objects.count() == 0
            assert TABLES[previous].objects.count() == 2
            assert PermissionAuditEvent.objects.count() == before_audit
            assert RebacResource.objects.count() == before_refs
            assert any(issue.id == "rebac.E031" for issue in diagnostics())
            assert not any(issue.id == "rebac.W022" for issue in diagnostics())


@pytest.mark.second_database
def test_write_guard_is_once_per_process_and_alias():
    with override_settings(REBAC_LOCAL_BACKEND_STORAGE=app_settings.REBAC_LOCAL_BACKEND_STORAGE):
        install_schema(POLICY)
        for alias in ("default", "second"):
            with route_to(alias), CaptureQueriesContext(connections[alias]) as queries:
                write_relationships([tuple_for("1")])
                # A new backend in the same process must share the successful guard.
                another = LocalBackend()
                another.set_schema(parse_zed(POLICY))
                another.write_relationships([tuple_for("2")])
            probes = [
                sql
                for sql in table_queries(queries)
                if sql.startswith(f"SELECT 1 AS {connections[alias].ops.quote_name('a')}")
                and "LIMIT 1" in sql
            ]
            assert len(probes) == 2, probes


def contents(model, using="default"):
    return sorted(
        (
            row.resource_type,
            row.resource_id,
            row.relation,
            row.subject_type,
            row.subject_id,
            row.optional_subject_relation,
            row.caveat_name,
            str(row.caveat_context),
            str(row.expires_at),
            row.written_at_xid,
        )
        for row in model.objects.using(using).all()
    )


@pytest.mark.contract("WRITE.migrate-storage", "WRITE.migrate-storage-answers")
def test_copy_back_refuses_stale_grants_or_replaces_exactly():
    original = app_settings.REBAC_LOCAL_BACKEND_STORAGE
    other = "registry" if original == "denormalized" else "denormalized"
    with override_settings(REBAC_LOCAL_BACKEND_STORAGE=original):
        local = install_schema(POLICY)
        write_relationships([tuple_for("1"), tuple_for("2")])
        call_command(
            "rebac",
            "migrate-storage",
            "--to",
            other,
            stdout=StringIO(),
            stderr=StringIO(),
            skip_checks=False,
        )
    with override_settings(REBAC_LOCAL_BACKEND_STORAGE=other):
        delete_relationship(tuple_for("2"))
        expected = contents(TABLES[other])
        stale = contents(TABLES[original])
        for dry_run in (False, True):
            with pytest.raises(CommandError, match=r"non-empty.*Stop relationship writes"):
                call_command(
                    "rebac",
                    "migrate-storage",
                    "--to",
                    original,
                    dry_run=dry_run,
                    stdout=StringIO(),
                    stderr=StringIO(),
                )
            assert contents(TABLES[original]) == stale
        call_command(
            "rebac",
            "migrate-storage",
            "--to",
            original,
            replace=True,
            dry_run=True,
            stdout=StringIO(),
        )
        assert contents(TABLES[original]) == stale
        call_command(
            "rebac",
            "migrate-storage",
            "--to",
            original,
            replace=True,
            batch=1,
            stdout=StringIO(),
            stderr=StringIO(),
            skip_checks=False,
        )
        assert contents(TABLES[original]) == expected == contents(TABLES[other])
    with override_settings(REBAC_LOCAL_BACKEND_STORAGE=original):
        for person in ("1", "2"):
            assert local.check_access(
                subject=SubjectRef.of("person", person),
                action="read",
                resource=ObjectRef("storage/role", "readers"),
            ).allowed == (person == "1")


@pytest.mark.contract("WRITE.migrate-storage")
@pytest.mark.second_database
def test_copy_uses_explicit_alias_and_refuses_empty_source_over_grants():
    configured = app_settings.REBAC_LOCAL_BACKEND_STORAGE
    source = "registry" if configured == "denormalized" else "denormalized"
    seed(source, "second")
    call_command(
        "rebac",
        "migrate-storage",
        "--to",
        configured,
        database="second",
        stdout=StringIO(),
        stderr=StringIO(),
        skip_checks=False,
    )
    assert contents(TABLES[configured], "second") == contents(TABLES[source], "second")
    assert not TABLES[configured].objects.exists()
    before = contents(TABLES[configured], "second")
    TABLES[source].objects.using("second").all().delete()
    for dry_run in (False, True):
        with pytest.raises(
            CommandError, match="is empty; refusing to empty the destination"
        ) as error:
            call_command(
                "rebac",
                "migrate-storage",
                "--to",
                configured,
                database="second",
                replace=True,
                dry_run=dry_run,
                skip_checks=False,
                stdout=StringIO(),
                stderr=StringIO(),
            )
        assert f"{TABLES[configured].__name__}.objects.using('second').all().delete()" in str(
            error.value
        )
        assert contents(TABLES[configured], "second") == before
        assert not TABLES[source].objects.using("second").exists()
        assert not TABLES[configured].objects.exists()


@pytest.mark.contract("WRITE.migrate-storage")
def test_replacement_rolls_back_deletion_and_earlier_batches_on_copy_failure():
    configured = app_settings.REBAC_LOCAL_BACKEND_STORAGE
    source = "registry" if configured == "denormalized" else "denormalized"
    seed(configured, subject="old")
    seed(source, subject="1")
    seed(source, subject="2", relation="blocked")
    model = TABLES[configured]
    before = contents(model)
    refs_before = RebacResource.objects.count()
    constraint = CheckConstraint(condition=~Q(relation="blocked"), name="spec_copy_blocked")
    model._meta.constraints.append(constraint)
    with connection.schema_editor() as editor:
        editor.add_constraint(model, constraint)
    try:
        with pytest.raises(IntegrityError):
            call_command(
                "rebac",
                "migrate-storage",
                "--to",
                configured,
                replace=True,
                batch=1,
                stdout=StringIO(),
                stderr=StringIO(),
            )
        assert contents(model) == before
        assert RebacResource.objects.count() == refs_before
        assert TABLES[source].objects.count() == 2
    finally:
        model._meta.constraints.remove(constraint)
        with connection.schema_editor() as editor:
            editor.remove_constraint(model, constraint)
