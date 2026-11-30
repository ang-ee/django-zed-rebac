"""One refusal instance raised by several writes is recorded for each of them.

Application code may raise the same ``PermissionDenied`` every time: a
``pre_save`` receiver that keeps one structured refusal and raises it for each
refused save. An owner marked a refusal it had kept, on the exception itself,
so that a write waiting for a worker would not record the worker's refusal a
second time. The mark outlived the write. Every later write refused with the
same instance left no row, and where the first row was rolled back with its
caller's transaction, no row was left at all.

Here a write knows what was kept by the writes started within it, and by no
other: each write that raises the instance on its own records it, whether the
writes follow each other, are open at once, or are made inside one outer
write. A refusal that only passes a write on its way out is still recorded
once (``test_denial_audit_owners.py``).
"""

from __future__ import annotations

import contextvars
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from django.db import connection, transaction
from django.db.models.signals import post_save, pre_save
from django.test.utils import CaptureQueriesContext

from rebac import ObjectRef, PermissionDenied, audit, to_object_ref
from rebac.models import PermissionAuditEvent
from tests.denied_writes import ALICE, build_world
from tests.testapp.models import Folder

pytestmark = [pytest.mark.django_db, pytest.mark.pg_delta]


@pytest.fixture
def world(settings):
    settings.REBAC_AUDIT_DENIALS = True
    return build_world()


@pytest.fixture
def locked(world):
    """Every save of ALICE's folder is refused by a receiver that raises one instance."""
    refusal = PermissionDenied(
        "Locked.", actor=ALICE, action="publish", resource=to_object_ref(world.mine)
    )

    def refuse(sender, instance, **kwargs):
        if instance.pk == world.mine.pk:
            raise refusal

    pre_save.connect(refuse, sender=Folder, weak=False, dispatch_uid="shared-refusal")
    yield refusal
    pre_save.disconnect(sender=Folder, dispatch_uid="shared-refusal")


def _refused_save(world, locked) -> None:
    mine = Folder.objects.with_actor(ALICE).get(pk=world.mine.pk)
    with pytest.raises(PermissionDenied) as raised:
        mine.save()
    assert raised.value is locked


def _recorded() -> list[str]:
    return list(
        PermissionAuditEvent.objects.filter(reason__startswith="denied:")
        .order_by("pk")
        .values_list("target_repr", flat=True)
    )


def test_each_refused_save_leaves_its_row(world, locked):
    row = f"{to_object_ref(world.mine)}#publish"
    _refused_save(world, locked)
    assert _recorded() == [row]
    _refused_save(world, locked)
    assert _recorded() == [row, row]
    # The refusal is as it was raised: what was kept is not written on it.
    assert vars(locked) == {
        "actor": ALICE,
        "action": "publish",
        "resource": to_object_ref(world.mine),
    }


def test_a_save_refused_after_the_first_row_was_rolled_back_leaves_its_row(world, locked):
    with transaction.atomic():
        _refused_save(world, locked)
        assert len(_recorded()) == 1
        transaction.set_rollback(True)
    assert _recorded() == []
    _refused_save(world, locked)
    assert _recorded() == [f"{to_object_ref(world.mine)}#publish"]


def test_two_saves_refused_inside_one_write_leave_two_rows(world, locked):
    """A receiver of an outer save tries the refused save twice and carries on:
    two refused writes, written when the outer one ends."""

    def try_twice(sender, instance, **kwargs):
        if instance.pk == world.root.pk:
            _refused_save(world, locked)
            _refused_save(world, locked)
            assert _recorded() == []

    post_save.connect(try_twice, sender=Folder, weak=False, dispatch_uid="shared-refusal-outer")
    try:
        root = Folder.objects.with_actor(ALICE).get(pk=world.root.pk)
        with CaptureQueriesContext(connection) as queries:
            root.save()
    finally:
        post_save.disconnect(sender=Folder, dispatch_uid="shared-refusal-outer")
    assert _recorded() == [f"{to_object_ref(world.mine)}#publish"] * 2
    inserted = [
        query["sql"]
        for query in queries.captured_queries
        if query["sql"].startswith("INSERT") and "denied:" in query["sql"]
    ]
    assert len(inserted) == 2


@pytest.mark.parametrize("started", ["independently", "within one write that then lets it out"])
def test_two_writes_open_at_once_each_record_the_instance(settings, monkeypatch, started):
    """Neither write was started within the other: the second is not excused by
    the first, although it was open before the first recorded. A write both
    were started within adds no row when the refusal leaves it too."""
    settings.REBAC_AUDIT_DENIALS = True
    written: list[PermissionDenied] = []
    monkeypatch.setattr(audit, "emit_denial", written.append)
    shared = PermissionDenied(
        "refused", actor=ALICE, action="write", resource=ObjectRef("blog/post", "7")
    )
    first_open, second_open, first_ended = (threading.Event() for _ in range(3))

    def first() -> None:
        with audit.audit_denials():
            first_open.set()
            assert second_open.wait(5)
            raise shared

    def second() -> None:
        assert first_open.wait(5)
        with audit.audit_denials():
            second_open.set()
            assert first_ended.wait(5)
            raise shared

    def both() -> None:
        with ThreadPoolExecutor(max_workers=2) as pool:
            one = pool.submit(contextvars.copy_context().run, first)
            other = pool.submit(contextvars.copy_context().run, second)
            assert one.exception(5) is shared
            first_ended.set()
            other.result(5)

    with pytest.raises(PermissionDenied) as raised:
        if started == "independently":
            both()
        else:
            with audit.audit_denials():
                both()
    assert raised.value is shared
    assert written == [shared, shared]
