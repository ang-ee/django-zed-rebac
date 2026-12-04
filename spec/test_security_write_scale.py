"""Captured deletes and concurrent TOUCH keep their public audit contract at scale."""

from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from threading import Barrier, Event

import pytest
from django.apps import apps
from django.core.management import call_command
from django.db import connection, connections

from rebac import ObjectRef, RelationshipTuple, SubjectRef, system_context, write_relationships
from rebac.backends import reset_backend
from rebac.models import (
    PermissionAuditEvent,
    RebacResource,
    RelationshipRegistry,
    active_relationship_model,
)
from spec.app.models import Doc
from spec.security import security_world

ZED = """
definition spec/person {}
definition spec/doc {
    relation viewer: spec/person
    permission read = viewer
    permission delete = viewer
}
"""
COUNT = 70_000


def populate():
    """Ordinary public ORM imports, as for an application data migration."""
    with system_context(reason="large cleanup fixture"):
        doc = Doc.objects.create(pk=1)
    model = active_relationship_model()
    if model is RelationshipRegistry:
        resource = RebacResource.objects.create(resource_type="spec/doc", resource_id="1")
        subjects = RebacResource.objects.bulk_create(
            [
                RebacResource(resource_type="spec/person", resource_id=f"s{i:05}")
                for i in range(COUNT)
            ],
            batch_size=500,
        )
        rows = [
            model(resource_fk=resource, subject_fk=subject, relation="viewer")
            for subject in subjects
        ]
    else:
        rows = [
            model(
                resource_type="spec/doc",
                resource_id="1",
                relation="viewer",
                subject_type="spec/person",
                subject_id=f"s{i:05}",
            )
            for i in range(COUNT)
        ]
    model.objects.bulk_create(rows, batch_size=500)
    assert model.objects.count() == COUNT
    return doc


def assert_retired():
    assert not active_relationship_model().objects.exists()
    events = PermissionAuditEvent.objects.filter(kind="rel.revoke")
    assert events.count() == COUNT
    assert events.values("target_repr").distinct().count() == COUNT
    assert not events.exclude(
        before={"caveat_name": "", "caveat_context": None, "expires_at": None}
    ).exists()
    assert not events.filter(after__isnull=False).exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.slow
@pytest.mark.contract(
    "WRITE.deleted-object-cleanup",
    "WRITE.cleanup-transactional",
    "AUDIT.tier3-mutation",
    "WRITE.audited-delete-chunks",
)
def test_seventy_thousand_relationships_object_delete():
    with security_world(ZED):
        doc = populate()
        with system_context(reason="large cleanup"):
            doc.delete()
        assert_retired()


@pytest.mark.django_db(transaction=True)
@pytest.mark.slow
@pytest.mark.contract(
    "SCHEMA.prune-stale", "AUDIT.sync-row", "AUDIT.tier3-mutation", "WRITE.audited-delete-chunks"
)
def test_seventy_thousand_relationships_sync_retirement(tmp_path, monkeypatch):
    source = tmp_path / "permissions.zed"
    source.write_text(ZED)
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    try:
        call_command("rebac", "sync", stdout=StringIO())
        populate()
        source.write_text("definition spec/person {}\ndefinition spec/doc {}\n")
        call_command("rebac", "sync", "--prune-stale", "--yes", stdout=StringIO())
        assert_retired()
    finally:
        reset_backend()


@pytest.mark.django_db(transaction=True)
@pytest.mark.slow
@pytest.mark.contract(
    "WRITE.write-atomic",
    "AUDIT.follows-transaction",
    "AUDIT.tier3-mutation",
    "WRITE.touch-lock-order",
)
def test_overlapping_touch_batches_lock_in_identity_order(record_property):
    # The same 200 identities, reversed by the second writer. Insertion order
    # deliberately differs from lexical identity order too.
    batch = [
        RelationshipTuple(
            ObjectRef("spec/doc", "1"), "viewer", SubjectRef.of("spec/person", str(i))
        )
        for i in range(200)
    ]
    with security_world(ZED):
        write_relationships(batch)
        table = active_relationship_model()._meta.db_table
        if connection.features.has_select_for_update:
            ready = Barrier(2)
            captured = [Event(), Event()]

            def touch(index, values):
                db = connections["default"]
                met = False

                def meet(execute, sql, params, many, context):
                    nonlocal met
                    first = not met and "FOR UPDATE" in sql and table in sql
                    if first:
                        met = True
                        ready.wait(timeout=10)
                    result = execute(sql, params, many, context)
                    if first:
                        captured[index].set()
                        # Opposite-order captures can both acquire their first
                        # batch before continuing. Correctly ordered captures
                        # block the second writer; the first must proceed alone.
                        captured[1 - index].wait(timeout=1)
                    return result

                try:
                    with db.execute_wrapper(meet):
                        write_relationships(values)
                finally:
                    db.close()

            with ThreadPoolExecutor(max_workers=2) as pool:
                jobs = [pool.submit(touch, 0, batch), pool.submit(touch, 1, list(reversed(batch)))]
                for job in jobs:
                    job.result(timeout=30)
            record_property("spec.writer_overlap", "200 reversed identities, concurrent row locks")
        else:
            write_relationships(batch)
            write_relationships(reversed(batch))
            record_property("spec.writer_overlap", "serialized: backend has no row locks")
        assert active_relationship_model().objects.count() == 200
        events = PermissionAuditEvent.objects.filter(kind="rel.grant")
        assert events.count() == 600
        assert events.filter(before__isnull=False).count() == 400
        assert events.values("target_repr").distinct().count() == 200
