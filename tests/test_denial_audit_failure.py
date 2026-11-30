"""A denial row that cannot be written does not fail a write that was applied.

A refusal caught inside a write (a receiver tries a second save and carries
on) is recorded when the outer write ends, after its transaction. When that
insert failed (the audit table missing, the connection lost), the database
error was raised out of a write that had already been applied: a caller that
retried it wrote twice.

Here the failure is logged on ``rebac.audit`` with what was refused, the write
returns as it would have, and the caller's transaction stays usable. So does
an unrelated error that is leaving the write: it is not replaced. A refusal
that is itself leaving the write is still replaced by the audit's error, as in
0.39.0, and there too the caller's transaction goes on: inside a transaction
the row is inserted under a savepoint, which a caller in autocommit does not
pay for. A transaction is also open where autocommit is off, outside any
atomic block.
"""

from __future__ import annotations

import logging

import pytest
from django.db import DatabaseError, connection, transaction
from django.db.models.signals import post_save
from django.test.utils import CaptureQueriesContext

from rebac import PermissionDenied, audit, to_object_ref
from rebac.models import PermissionAuditEvent
from tests.denied_writes import ALICE, REFUSED, build_world
from tests.testapp.models import Folder

pytestmark = [pytest.mark.django_db, pytest.mark.pg_delta]

BY_NAME = {refused.name: refused for refused in REFUSED}
REFUSED_SAVE = BY_NAME["save"]


@pytest.fixture
def world(settings):
    settings.REBAC_AUDIT_DENIALS = True
    settings.REBAC_FIELD_READ_MODE = "redact"
    return build_world()


@pytest.fixture
def no_audit_table(world):
    """The audit table is gone until the test's transaction rolls back: every
    insert into it fails in the database."""
    table = PermissionAuditEvent._meta.db_table
    quote = connection.ops.quote_name
    with connection.cursor() as cursor:
        cursor.execute(f"ALTER TABLE {quote(table)} RENAME TO {quote(table + '_gone')}")


def _rename_with(world, receiver) -> None:
    """ALICE renames her folder; ``receiver`` runs inside that save."""
    post_save.connect(receiver, sender=Folder, weak=False, dispatch_uid="denial-audit-failure")
    try:
        mine = Folder.objects.with_actor(ALICE).get(pk=world.mine.pk)
        mine.name = "renamed"
        mine.save()
    finally:
        post_save.disconnect(sender=Folder, dispatch_uid="denial-audit-failure")


def _logged(caplog) -> list[tuple[int, str, bool]]:
    return [
        (record.levelno, record.getMessage(), bool(record.exc_info))
        for record in caplog.records
        if record.name == "rebac.audit"
    ]


def _failure(world) -> tuple[int, str, bool]:
    refused = to_object_ref(world.viewed)
    return (logging.ERROR, f"Denial audit row not written: {ALICE} cannot write {refused}", True)


def test_a_write_that_was_applied_returns_and_the_failure_is_logged(world, no_audit_table, caplog):
    def try_to_retitle(sender, instance, **kwargs):
        with pytest.raises(PermissionDenied):
            REFUSED_SAVE.write(world)

    with transaction.atomic():
        _rename_with(world, try_to_retitle)
        # The caller's transaction goes on after the failed insert.
        assert Folder._base_manager.get(pk=world.mine.pk).name == "renamed"
    assert _logged(caplog) == [_failure(world)]


def test_another_error_leaving_the_write_is_not_replaced(world, no_audit_table, caplog):
    def try_to_retitle_then_fail(sender, instance, **kwargs):
        with pytest.raises(PermissionDenied):
            REFUSED_SAVE.write(world)
        raise ValueError("unrelated")

    with pytest.raises(ValueError, match="unrelated"), transaction.atomic():
        _rename_with(world, try_to_retitle_then_fail)
    assert Folder._base_manager.get(pk=world.mine.pk).name == "mine"
    assert _logged(caplog) == [_failure(world)]


@pytest.mark.parametrize(
    "name", ["save", "queryset update of a backed edge", "related-manager add", "queryset delete"]
)
def test_a_refusal_leaving_the_write_is_replaced_by_the_audits_error(
    world, no_audit_table, caplog, name
):
    """As in 0.39.0, the caller of a refused write gets the database error. Its
    transaction goes on: what it wrote before stays, and its next statement runs."""
    with transaction.atomic():
        Folder._base_manager.filter(pk=world.mine.pk).update(name="written before")
        with pytest.raises(DatabaseError):
            BY_NAME[name].write(world)
        assert Folder._base_manager.get(pk=world.mine.pk).name == "written before"
    assert Folder._base_manager.get(pk=world.mine.pk).name == "written before"
    assert _logged(caplog) == []


def _verbs(queries: CaptureQueriesContext) -> list[str]:
    return [query["sql"].split(None, 1)[0] for query in queries.captured_queries]


def test_a_row_written_inside_a_callers_transaction_costs_a_savepoint(world):
    with transaction.atomic(), CaptureQueriesContext(connection) as queries:
        with pytest.raises(PermissionDenied):
            REFUSED_SAVE.write(world)
    assert _verbs(queries)[-3:] == ["SAVEPOINT", "INSERT", "RELEASE"]


@pytest.mark.django_db(transaction=True)
def test_a_row_written_in_autocommit_costs_its_insert_alone(world):
    """No transaction is open that a failed insert could harm: none is opened."""
    with CaptureQueriesContext(connection) as queries, pytest.raises(PermissionDenied):
        REFUSED_SAVE.write(world)
    verbs = _verbs(queries)
    assert verbs[-1] == "INSERT" and verbs[-2] != "BEGIN" and "SAVEPOINT" not in verbs


@pytest.mark.django_db(transaction=True)
def test_a_transaction_open_with_autocommit_off_stays_usable(world, monkeypatch, caplog):
    """With autocommit off (the ``AUTOCOMMIT`` setting, ``set_autocommit(False)``)
    the caller's transaction is open outside any atomic block. The row is
    inserted under a savepoint there too. Without one, an insert the database
    refuses aborts the transaction on PostgreSQL: the caller's next statement
    fails, and what it wrote before is lost."""

    def refused_by_the_database(denied: PermissionDenied) -> None:
        PermissionAuditEvent.objects.create(kind=None)

    def try_to_retitle(sender, instance, **kwargs):
        with pytest.raises(PermissionDenied):
            REFUSED_SAVE.write(world)

    monkeypatch.setattr(audit, "emit_denial", refused_by_the_database)
    transaction.set_autocommit(False)
    try:
        Folder._base_manager.filter(pk=world.root.pk).update(name="written before")
        with CaptureQueriesContext(connection) as queries:
            _rename_with(world, try_to_retitle)
        assert Folder._base_manager.get(pk=world.mine.pk).name == "renamed"
        transaction.commit()
    finally:
        transaction.rollback()
        transaction.set_autocommit(True)
    assert Folder._base_manager.get(pk=world.root.pk).name == "written before"
    table = PermissionAuditEvent._meta.db_table
    verbs = _verbs(queries)
    refused = max(
        index
        for index, query in enumerate(queries.captured_queries)
        if query["sql"].startswith("INSERT") and table in query["sql"]
    )
    assert verbs[refused - 1 : refused + 2] == ["SAVEPOINT", "INSERT", "ROLLBACK"]
    assert _logged(caplog) == [_failure(world)]
