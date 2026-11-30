"""A refused write leaves one denial row, written once, naming what was refused.

With ``REBAC_AUDIT_DENIALS = True`` a write a gate refuses is meant to leave a
``PermissionAuditEvent`` row. It did for some refusals only:

- The row was built from the exception's message, split on the word
  " cannot ". A save refused in other words (a hidden field, an expression
  over one, an edge that would move) left no row, and a ``PermissionDenied``
  of the application's own that contained the word left one.
- A queryset ``update()``, ``delete()``, ``bulk_update()`` or ``bulk_create()``
  refused for its own rows left no row.
- A delete refused for a row it cascades to was recorded against the row the
  delete started from, and not at all when the delete was a queryset's. A
  save refused inside another write was recorded against the outer row.
- The row was written twice: inside the gate's transaction, which the refusal
  rolls back, and again after it. Where Django runs the save in a transaction
  of its own (``get_or_create()``, ``update_or_create()``, a receiver of a
  related-manager change), the second row was rolled back as well.

Here every refused write of ``tests/denied_writes.py`` leaves exactly one row,
inserted once, built from what the refusal carries. The rows are written
around transactions and savepoints, so the module runs on PostgreSQL too.
"""

from __future__ import annotations

import contextvars

import pytest
from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.db.models.signals import m2m_changed, post_save, pre_save
from django.test.utils import CaptureQueriesContext

from rebac import PermissionDenied, RelationshipTuple, actor_context, sudo, to_object_ref
from rebac.models import PermissionAuditEvent
from rebac.testing import install_schema
from tests.denied_writes import ALICE, REFUSED, build_world
from tests.testapp.models import BackingEntry, BackingRound, Folder, Post

pytestmark = [pytest.mark.django_db, pytest.mark.pg_delta]

BY_NAME = {refused.name: refused for refused in REFUSED}


@pytest.fixture
def world(settings):
    settings.REBAC_AUDIT_DENIALS = True
    settings.REBAC_FIELD_READ_MODE = "redact"
    return build_world()


def _denials() -> list[tuple[str, str, str, str, str]]:
    return list(
        PermissionAuditEvent.objects.filter(reason__startswith="denied:")
        .order_by("pk")
        .values_list("kind", "actor_subject_type", "actor_subject_id", "target_repr", "reason")
    )


def _row(action: str, resource: object) -> tuple[str, str, str, str, str]:
    """The row of ALICE's refused ``action`` on ``resource``."""
    kind = "rel.revoke" if action == "delete" else "rel.grant"
    reason = f"denied: {ALICE} cannot {action} {resource}"
    return (kind, ALICE.subject_type, ALICE.subject_id, f"{resource}#{action}", reason)


def _inserted(queries: CaptureQueriesContext) -> int:
    """How many denial rows were sent to the database, kept or rolled back."""
    table = PermissionAuditEvent._meta.db_table
    return sum(
        query["sql"].startswith("INSERT") and table in query["sql"] and "denied:" in query["sql"]
        for query in queries.captured_queries
    )


@pytest.mark.parametrize("refused", REFUSED, ids=lambda refused: refused.name)
def test_a_refused_write_leaves_one_row_written_once(world, refused):
    with CaptureQueriesContext(connection) as queries, pytest.raises(PermissionDenied):
        refused.write(world)
    assert _denials() == [_row(refused.action, refused.resource(world))]
    assert _inserted(queries) == 1


@pytest.mark.parametrize("name", ["save", "queryset update", "queryset delete"])
def test_nothing_is_recorded_while_the_setting_is_off(world, settings, name):
    settings.REBAC_AUDIT_DENIALS = False
    with CaptureQueriesContext(connection) as queries, pytest.raises(PermissionDenied):
        BY_NAME[name].write(world)
    assert (_denials(), _inserted(queries)) == ([], 0)


class _Asked:
    """A router that only notes the models it is asked about."""

    def __init__(self) -> None:
        self.models: list[type] = []

    def db_for_write(self, model, **hints):
        self.models.append(model)


def test_a_write_that_kept_no_refusal_asks_nothing_of_the_audit(world, settings):
    """With the setting off, or with nothing refused, a write does not look up
    where audit rows go."""
    asked = _Asked()
    settings.DATABASE_ROUTERS = [asked]
    mine = Folder.objects.with_actor(ALICE).get(pk=world.mine.pk)
    mine.save()
    settings.REBAC_AUDIT_DENIALS = False
    with pytest.raises(PermissionDenied):
        BY_NAME["save"].write(world)
    assert Folder in asked.models and PermissionAuditEvent not in asked.models
    settings.REBAC_AUDIT_DENIALS = True
    with pytest.raises(PermissionDenied):
        BY_NAME["save"].write(world)
    assert PermissionAuditEvent in asked.models


@pytest.mark.parametrize("name", ["queryset update", "queryset delete"])
def test_a_refused_statement_leaves_one_row_however_many_rows_it_refuses(world, name):
    """One row for the statement, and no statement of the audit's for each of its rows."""
    statements = []
    # The first statement also fills the caches the later ones read.
    for more in (1, 2, 9):
        with sudo(reason="test.fixture"):
            added = [Post.objects.create(title="more", folder=world.mine) for _ in range(more)]
        world.local.write_relationships(
            [RelationshipTuple(to_object_ref(row), "viewer", ALICE) for row in added]
        )
        PermissionAuditEvent.objects.all().delete()
        with CaptureQueriesContext(connection) as queries, pytest.raises(PermissionDenied):
            BY_NAME[name].write(world)
        assert len(_denials()) == 1
        statements.append(len(queries))
    assert statements[1] == statements[2]


BACKING_WRITES = {
    "save": lambda entry, other: entry.save(),
    "delete": lambda entry, other: entry.delete(),
    "queryset update": lambda entry, other: BackingEntry.objects.filter(pk=entry.pk).update(
        responder=other
    ),
    "queryset delete": lambda entry, other: BackingEntry.objects.filter(pk=entry.pk).delete(),
    "bulk_update": lambda entry, other: BackingEntry.objects.bulk_update([entry], ["responder"]),
    "bulk_create": lambda entry, other: BackingEntry.objects.bulk_create(
        [BackingEntry(round=entry.round, responder=other)]
    ),
    "get_or_create": lambda entry, other: BackingEntry.objects.get_or_create(
        round=entry.round, responder=other
    ),
    "update_or_create": lambda entry, other: BackingEntry.objects.update_or_create(
        pk=entry.pk, defaults={"responder": other}
    ),
}


@pytest.mark.parametrize("write", BACKING_WRITES)
def test_a_refused_write_to_a_backing_model_names_the_declaring_resource(settings, write):
    """A model that is no resource is refused for the resource whose edge its column
    backs: the round, whose responders the entries are."""
    settings.REBAC_AUDIT_DENIALS = True
    install_schema("""
        definition auth/user {}
        definition test/backinground {
            relation owner: auth/user
            relation responders: auth/user // rebac:field=entries__responder
            permission read = owner
            permission write = owner
        }
    """)
    with sudo(reason="test.fixture"):
        round_ = BackingRound.objects.create()
        first, second = (get_user_model().objects.create(username=name) for name in "ab")
        entry = BackingEntry.objects.create(round=round_, responder=first)
    entry.responder = second
    with (
        actor_context(ALICE),
        CaptureQueriesContext(connection) as queries,
        pytest.raises(PermissionDenied),
    ):
        BACKING_WRITES[write](entry, second)
    assert list(BackingEntry._base_manager.values_list("responder", flat=True)) == [first.pk]
    assert _denials() == [_row("write", to_object_ref(round_))]
    assert _inserted(queries) == 1


def test_a_save_refused_inside_another_write_is_recorded_against_its_own_row(world):
    """A receiver of the outer save saves a row ALICE may not write: the refusal
    undoes both, and the one row names the row that was refused."""

    def also_retitle(sender, instance, **kwargs):
        BY_NAME["save"].write(world)

    post_save.connect(also_retitle, sender=Folder, weak=False, dispatch_uid="denial-audit")
    try:
        mine = Folder.objects.with_actor(ALICE).get(pk=world.mine.pk)
        mine.name = "renamed"
        with CaptureQueriesContext(connection) as queries, pytest.raises(PermissionDenied):
            mine.save()
    finally:
        post_save.disconnect(sender=Folder, dispatch_uid="denial-audit")
    assert Folder._base_manager.get(pk=world.mine.pk).name == "mine"
    assert _denials() == [_row("write", to_object_ref(world.viewed))]
    assert _inserted(queries) == 1


def test_a_refusal_the_outer_write_survives_is_recorded_when_it_ends(world):
    """The receiver catches the refusal and the outer save commits: the refused
    save is still recorded, once."""

    def try_to_retitle(sender, instance, **kwargs):
        with pytest.raises(PermissionDenied):
            BY_NAME["save"].write(world)
        assert _denials() == []

    post_save.connect(try_to_retitle, sender=Folder, weak=False, dispatch_uid="denial-audit")
    try:
        mine = Folder.objects.with_actor(ALICE).get(pk=world.mine.pk)
        mine.name = "renamed"
        with CaptureQueriesContext(connection) as queries:
            mine.save()
    finally:
        post_save.disconnect(sender=Folder, dispatch_uid="denial-audit")
    assert Folder._base_manager.get(pk=world.mine.pk).name == "renamed"
    assert _denials() == [_row("write", to_object_ref(world.viewed))]
    assert _inserted(queries) == 1


class Locked(PermissionDenied):
    """A subclass that uses the three names for values of its own."""

    def __init__(self, user, row):
        super().__init__("Locked.")
        self.actor, self.action, self.resource = user, "publish", row


def test_a_refusal_of_the_applications_own_is_recorded_when_it_names_what_it_refused(world):
    """The wording decides nothing: " cannot " in a message records no row, and a
    refusal that carries its actor, action and resource records them. One that
    holds other values under those names reaches the caller as it was raised."""
    refusals = [
        PermissionDenied(f"Denied: {ALICE} cannot publish this"),
        PermissionDenied("Locked.", actor=ALICE, action="publish"),
        Locked(get_user_model()(username="alice"), world.mine),
        PermissionDenied(
            "Locked.", actor=ALICE, action="publish", resource=to_object_ref(world.mine)
        ),
    ]
    raised = iter(refusals)

    def refuse(sender, instance, **kwargs):
        raise next(raised)

    pre_save.connect(refuse, sender=Folder, weak=False, dispatch_uid="denial-audit")
    try:
        recorded = []
        for refusal in refusals:
            mine = Folder.objects.with_actor(ALICE).get(pk=world.mine.pk)
            with pytest.raises(PermissionDenied) as caught:
                mine.save()
            assert caught.value is refusal
            recorded.append(_denials())
    finally:
        pre_save.disconnect(sender=Folder, dispatch_uid="denial-audit")
    assert recorded == [[], [], [], [_row("publish", to_object_ref(world.mine))]]


def test_a_context_copied_during_a_write_records_its_own_refusals_later(world):
    """A receiver hands the running context to work that outlives the write (a
    task, a thread). A write refused there later is its own outermost owner, not
    part of the write that has ended: also one made of several owners, whose
    row is written when the outermost of them has ended."""
    copied = []

    def keep_context(sender, instance, **kwargs):
        copied.append(contextvars.copy_context())

    post_save.connect(keep_context, sender=Folder, weak=False, dispatch_uid="denial-audit")
    try:
        mine = Folder.objects.with_actor(ALICE).get(pk=world.mine.pk)
        mine.save()
    finally:
        post_save.disconnect(sender=Folder, dispatch_uid="denial-audit")
    later = [
        BY_NAME[name]
        for name in ("save", "queryset update", "bulk_update", "save that changes a backed edge")
    ]
    for refused in later:
        with pytest.raises(PermissionDenied):
            copied[0].run(refused.write, world)
    assert _denials() == [_row(refused.action, refused.resource(world)) for refused in later]


def test_the_row_follows_the_callers_transaction(world):
    with transaction.atomic():
        with pytest.raises(PermissionDenied):
            BY_NAME["queryset update"].write(world)
        assert len(_denials()) == 1
        transaction.set_rollback(True)
    assert _denials() == []


def _save_while_collecting(world):
    """A receiver of a related-manager change saves a row ALICE may not write."""

    def also_retitle(sender, instance, action, **kwargs):
        if action == "post_add":
            BY_NAME["save"].write(world)

    through = Post.collections.through
    m2m_changed.connect(also_retitle, sender=through, weak=False, dispatch_uid="denial-audit")
    try:
        Post.objects.with_actor(ALICE).get(pk=world.edited.pk).collections.add(world.mine)
    finally:
        m2m_changed.disconnect(sender=through, dispatch_uid="denial-audit")


def test_a_refusal_that_dooms_the_callers_transaction_is_still_the_refusal(world):
    """Django changes a many-to-many relation in a block without a savepoint: a
    refusal that leaves it marks the caller's transaction for rollback. No row can
    be written into that transaction, and the caller still gets the refusal."""
    with pytest.raises(PermissionDenied) as raised, transaction.atomic():
        _save_while_collecting(world)
    assert raised.value.resource == to_object_ref(world.viewed)


@pytest.mark.django_db(transaction=True)
def test_a_save_refused_inside_a_related_manager_call_is_recorded(world):
    """With no transaction of the caller's, the call's own has rolled back when
    the row is written: it is kept."""
    with pytest.raises(PermissionDenied):
        _save_while_collecting(world)
    assert _denials() == [_row("write", to_object_ref(world.viewed))]
    assert not Post.collections.through._base_manager.exists()
