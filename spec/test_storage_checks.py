"""Startup diagnoses stored grants in the wrong layout without blocking repairs."""

from io import StringIO

import pytest
from django.core import checks
from django.core.management import call_command
from django.db import OperationalError, connection, connections
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from rebac.models import Relationship, RelationshipRegistry
from spec.databases import route_to

pytestmark = [
    pytest.mark.django_db(transaction=True, databases="__all__"),
    pytest.mark.contract("SCHEMA.storage-layout-data", "SCHEMA.W005"),
]
TABLES = {"denormalized": Relationship, "registry": RelationshipRegistry}


def seed(layout, using="default"):
    with route_to(using):
        TABLES[layout].objects.db_manager(using).create(
            resource_type="spec/doc",
            resource_id="1",
            relation="viewer",
            subject_type="auth/user",
            subject_id="1",
        )


def diagnostics():
    # These must run on ordinary startup, even without opt-in database checks.
    return [
        issue
        for issue in checks.run_checks(tags=["rebac"], databases=[])
        if issue.id in {"rebac.E031", "rebac.W005", "rebac.W022"}
    ]


def table_queries(captured):
    return [
        query["sql"]
        for query in captured
        if any(f'FROM "{model._meta.db_table}"' in query["sql"] for model in TABLES.values())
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
        assert f"{alternate} (" in error.msg and "has at least 1 relationship rows" in error.msg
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


def test_pending_rebac_migration_defers_probes():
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
        assert not table_queries(queries)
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
def test_only_migratable_aliases_are_probed():
    seed("registry", "second")
    with override_settings(
        REBAC_LOCAL_BACKEND_STORAGE="denormalized", DATABASE_ROUTERS=[RebacAliasRouter("second")]
    ):
        [error] = diagnostics()
        assert error.id == "rebac.E031" and "'second'" in error.msg
    with (
        override_settings(
            REBAC_LOCAL_BACKEND_STORAGE="denormalized",
            DATABASE_ROUTERS=[RebacAliasRouter("default")],
        ),
        CaptureQueriesContext(connections["second"]) as queries,
    ):
        assert not diagnostics()
    assert not queries


@pytest.mark.second_database
def test_unreachable_alias_is_skipped(monkeypatch):
    def unavailable():
        raise OperationalError("unreachable test alias")

    monkeypatch.setattr(connections["second"], "ensure_connection", unavailable)
    with override_settings(REBAC_LOCAL_BACKEND_STORAGE="denormalized"):
        assert not diagnostics()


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
