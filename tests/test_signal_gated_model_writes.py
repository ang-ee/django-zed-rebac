"""Which writes to a model gated only by the library's receivers are refused.

A model listed in ``REBAC_TRACKED_MODELS``, and the User and Group models, has
no write owner of the library's: its saves are gated by a ``pre_save``
receiver. The architecture document said their deletes "are not gated". The
delete of the row itself is not; the delete is refused all the same for what
the collector reaches from it.

Here a stage (``testapp.BackingStage``, tracked by the test settings) is named
by a task whose ``queue`` relation reads the stage's ``hidden`` column, and a
user owns a document that is deleted with them. ALICE holds nothing.
"""

from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.db import transaction

from rebac import PermissionDenied, SubjectRef, actor_context, sudo
from rebac.testing import install_schema
from tests.testapp.models import BackingDocument, BackingQueue, BackingStage, BackingTask

pytestmark = pytest.mark.django_db

ALICE = SubjectRef.of("auth/user", "alice")
SCHEMA = """
definition auth/user {}
definition test/backingqueue {
    relation owner: auth/user
    permission read = owner
    permission write = owner
}
definition test/backingtask {
    relation owner: auth/user
    relation queue: test/backingqueue // rebac:field={"path":"queue","filters":{"stage__hidden":false}}
    permission read = owner + queue->read
    permission write = owner
    permission delete = owner
}
definition test/backingdocument {
    relation owner: auth/user
    permission read = owner
    permission delete = owner
}
"""


@pytest.fixture
def stage():
    install_schema(SCHEMA)
    with sudo(reason="test.fixture"):
        return BackingStage.objects.create(hidden=False)


@pytest.fixture
def named(stage):
    """A task names the stage: the task's ``queue`` edge reads the stage's column."""
    with sudo(reason="test.fixture"):
        return BackingTask.objects.create(queue=BackingQueue.objects.create(), stage=stage)


def _save(stage):
    stage.hidden = True
    stage.save()


def _update(stage):
    BackingStage.objects.filter(pk=stage.pk).update(hidden=True)


def _bulk_update(stage):
    stage.hidden = True
    BackingStage.objects.bulk_update([stage], ["hidden"])


def _bulk_create(stage):
    BackingStage.objects.bulk_create([BackingStage(hidden=True)])


def _delete(stage):
    stage.delete()


def _queryset_delete(stage):
    BackingStage.objects.filter(pk=stage.pk).delete()


def _as_alice(write, row) -> None:
    # A refusal leaves Django's own block, which takes no savepoint.
    with transaction.atomic(), actor_context(ALICE):
        write(row)


def test_a_save_that_changes_a_column_the_policy_reads_is_refused(stage, named):
    with pytest.raises(PermissionDenied, match=f"cannot write test/backingtask:{named.pk}"):
        _as_alice(_save, stage)
    assert BackingStage.objects.get(pk=stage.pk).hidden is False


@pytest.mark.parametrize("write", [_update, _bulk_update, _bulk_create], ids=lambda w: w.__name__)
def test_a_queryset_write_is_not_gated(stage, named, write):
    _as_alice(write, stage)
    assert BackingStage.objects.filter(hidden=True).count() == 1


@pytest.mark.parametrize("delete", [_delete, _queryset_delete], ids=lambda d: d.__name__)
def test_the_delete_of_the_row_itself_is_not_gated(stage, delete):
    _as_alice(delete, stage)
    assert not BackingStage.objects.exists()


@pytest.mark.parametrize("delete", [_delete, _queryset_delete], ids=lambda d: d.__name__)
def test_a_delete_is_refused_for_a_watched_foreign_key_it_sets_to_null(stage, named, delete):
    """The collector clears the task's ``stage``, a column the task's edge reads."""
    with pytest.raises(PermissionDenied, match="Bulk write: row outside actor scope"):
        _as_alice(delete, stage)
    assert BackingTask._base_manager.get(pk=named.pk).stage_id == stage.pk


def test_a_delete_is_refused_for_a_resource_row_deleted_with_it():
    """The collector deletes the user's document, which ALICE may not delete."""
    install_schema(SCHEMA)
    with sudo(reason="test.fixture"), transaction.atomic():
        user = get_user_model().objects.create(username="owner")
        document = BackingDocument.objects.create(owner=user)
    with pytest.raises(PermissionDenied, match=f"cannot delete test/backingdocument:{document.pk}"):
        _as_alice(_delete, user)
    assert BackingDocument._base_manager.filter(pk=document.pk).exists()
