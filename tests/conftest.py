"""pytest-django configuration."""

from __future__ import annotations

import django
import pytest
from django.conf import settings


def pytest_configure() -> None:
    if not settings.configured:
        from . import settings as test_settings  # noqa: F401
    django.setup()
    if settings.DATABASES["default"].get("OPTIONS", {}).get("prepare_threshold") is not None:
        from django.db.backends.signals import connection_created

        connection_created.connect(_run_two_command_ddl_unprepared, dispatch_uid=__name__)


def _run_two_command_ddl_unprepared(sender, connection, **kwargs) -> None:
    """Under prepared statements, run Django's two-command DDL unprepared.

    Django's PostgreSQL schema editor adds a foreign key column to an existing
    table as one statement of two commands, ``ALTER TABLE ... REFERENCES ...;
    SET CONSTRAINTS ... IMMEDIATE``, and psycopg cannot prepare more than one
    command. Four migrations of the test app do that; the library's own
    migrations, and every other statement, run prepared.
    """
    if _unprepared_ddl not in connection.execute_wrappers:
        # First, so that a test's own execute_wrapper() pops its wrapper, not this one.
        connection.execute_wrappers.insert(0, _unprepared_ddl)


def _unprepared_ddl(execute, sql, params, many, context):
    if params is not None or many or not isinstance(sql, str) or "; SET CONSTRAINTS " not in sql:
        return execute(sql, params, many, context)
    raw = context["connection"].connection
    threshold, raw.prepare_threshold = raw.prepare_threshold, None
    try:
        return execute(sql, params, many, context)
    finally:
        raw.prepare_threshold = threshold


@pytest.fixture(scope="session")
def django_db_setup(django_db_setup, django_db_blocker):
    """Keep autovacuum away from the test database's tables on PostgreSQL.

    A test's rows are uncommitted or rolled back. Autovacuum becomes due on a
    table after an earlier test's rolled-back rows, visits it during a later
    test, and records it as empty (``reltuples = 0`` over the pages in use).
    PostgreSQL then takes the table to be empty whatever that test inserts and
    nests loops over it: a read of milliseconds runs for minutes, more often the
    slower the machine. A table never vacuumed is estimated from its size.

    A test that needs statistics analyzes the tables it filled, by name: a
    database-wide ``ANALYZE`` records every other table the same way, and
    nothing vacuums them afterwards.
    """
    from django.db import connection

    if connection.vendor != "postgresql":
        return
    with django_db_blocker.unblock(), connection.cursor() as cursor:
        cursor.execute("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()")
        for (table,) in cursor.fetchall():
            cursor.execute(
                f"ALTER TABLE {connection.ops.quote_name(table)} "
                "SET (autovacuum_enabled = false, toast.autovacuum_enabled = false)"
            )


@pytest.fixture(autouse=True)
def isolated_process_state():
    """Keep each worker's test order independent without touching test DB policy.

    pytest-django owns worker DB suffixes; tmp_path owns worker file isolation.
    Registrations made during collection belong to the test application and
    survive, while test-local registrations, schemas and memos do not leak.
    """
    from django.contrib.contenttypes.models import ContentType

    from rebac import actors, consistency, evaluator, resources, signals
    from rebac.backends import reset_backend
    from rebac.caveats import reset_cache
    from rebac.conf import app_settings
    from rebac.mixins import _delete_scopes, _insert_scope

    registries = (actors._subject_registry, resources._resource_registry)
    snapshots = [registry.copy() for registry in registries]
    slots = (
        (actors._current_actor, None),
        (actors._sudo_state, None),
        (consistency._current_zookie, consistency._NO_SCOPE),
        (evaluator._current_evaluator, None),
        (_delete_scopes, ()),
        (_insert_scope, None),
    )
    tokens = [(slot, slot.set(default)) for slot, default in slots]
    reset_backend()
    reset_cache()
    app_settings.reset()
    ContentType.objects.clear_cache()
    signals.connect_tracked_signals()
    try:
        yield
    finally:
        reset_backend()
        reset_cache()
        app_settings.reset()
        ContentType.objects.clear_cache()
        signals.connect_tracked_signals()
        for registry, snapshot in zip(registries, snapshots, strict=True):
            registry.clear()
            registry.update(snapshot)
        for slot, token in reversed(tokens):
            slot.reset(token)


@pytest.fixture(autouse=True)
def initial_policy(request):
    """Publish an initial empty policy for identity/sudo-only fixtures."""
    if request.node.get_closest_marker("django_db") is None and not any(
        name in request.fixturenames for name in ("db", "transactional_db")
    ):
        return
    request.getfixturevalue("_django_db_helper")
    from rebac import backend
    from tests.backend_setup import ensure_policy

    # Identity/sudo-only fixtures may write models before declaring a schema.
    # Publish the initial empty persisted policy explicitly, without a manual AST.
    ensure_policy(backend())


@pytest.fixture(autouse=True)
def close_worker_thread_connections(request):
    """Close the connections that threads opened for a test that awaits the ORM.

    Django runs a coroutine's sync parts on asgiref's single worker thread
    and iterates results on short-lived executor threads; a sync ``sudo()``
    reached from a coroutine writes its audit row on the library's fallback
    thread. Their connections outlive the test, and PostgreSQL cannot drop a
    test database while such a session exists. Those tests need
    ``transaction=True``, so only such tests pay for the extra loop.
    """
    yield
    marker = request.node.get_closest_marker("django_db")
    if marker is None or not marker.kwargs.get("transaction"):
        return
    import asyncio
    import gc

    from asgiref.sync import sync_to_async
    from django.db import connections

    from rebac import audit

    asyncio.run(sync_to_async(connections.close_all)())
    audit._shutdown_fallback_executor()
    gc.collect()
