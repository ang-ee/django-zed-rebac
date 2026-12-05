"""Isolation for the retained scale, vendor and typing checks only."""

import pytest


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
