"""Captured deletes and concurrent TOUCH keep their public audit contract at scale."""

from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from threading import Barrier, Event

import pytest
from django.apps import apps
from django.core.management import call_command
from django.db import OperationalError, connection, connections
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from rebac import (
    ObjectRef,
    RelationshipTuple,
    SubjectRef,
    backend,
    delete_relationships,
    system_context,
    write_relationships,
)
from rebac.backends import reset_backend
from rebac.models import (
    PermissionAuditEvent,
    RebacResource,
    RelationshipRegistry,
    active_relationship_model,
)
from rebac.types import RelationshipFilter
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
        RebacResource.objects.bulk_create(
            [
                RebacResource(resource_type="spec/person", resource_id=f"s{i:05}")
                for i in range(COUNT)
            ],
            batch_size=500,
        )
        # Read generated keys back: bulk_create cannot return them on MySQL.
        subjects = RebacResource.objects.filter(resource_type="spec/person").order_by("resource_id")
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


def assert_retired(audit_enabled, captured):
    assert not active_relationship_model().objects.exists()
    events = PermissionAuditEvent.objects.filter(kind="rel.revoke")
    assert events.count() == (COUNT if audit_enabled else 0)
    assert events.values("target_repr").distinct().count() == (COUNT if audit_enabled else 0)
    if not audit_enabled:
        assert not any(PermissionAuditEvent._meta.db_table in q["sql"] for q in captured)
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
    "AUDIT.master-switch",
)
@pytest.mark.parametrize("audit_enabled", [False, True])
def test_seventy_thousand_relationships_object_delete(audit_enabled):
    with security_world(ZED), override_settings(REBAC_AUDIT_ENABLED=audit_enabled):
        doc = populate()
        with system_context(reason="large cleanup"), CaptureQueriesContext(connection) as captured:
            doc.delete()
        assert_retired(audit_enabled, captured)


@pytest.mark.django_db(transaction=True)
@pytest.mark.slow
@pytest.mark.contract(
    "SCHEMA.prune-stale",
    "AUDIT.sync-row",
    "AUDIT.tier3-mutation",
    "WRITE.audited-delete-chunks",
    "AUDIT.master-switch",
)
@pytest.mark.parametrize("audit_enabled", [False, True])
def test_seventy_thousand_relationships_sync_retirement(tmp_path, monkeypatch, audit_enabled):
    source = tmp_path / "permissions.zed"
    source.write_text(ZED)
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    try:
        call_command("rebac", "sync", stdout=StringIO())
        populate()
        source.write_text("definition spec/person {}\ndefinition spec/doc {}\n")
        with (
            override_settings(REBAC_AUDIT_ENABLED=audit_enabled),
            CaptureQueriesContext(connection) as captured,
        ):
            call_command("rebac", "sync", "--prune-stale", "--yes", stdout=StringIO())
        assert_retired(audit_enabled, captured)
    finally:
        reset_backend()
        # Match security_world: transaction-test teardown preserves sequences,
        # but the next committed fixture's grants name freshly generated IDs.
        call_command("flush", database="default", interactive=False, verbosity=0)


@pytest.mark.django_db(transaction=True)
@pytest.mark.slow
@pytest.mark.contract(
    "WRITE.write-atomic",
    "AUDIT.follows-transaction",
    "AUDIT.tier3-mutation",
    "WRITE.touch-lock-order",
)
@pytest.mark.parametrize("audit_enabled", [False, True])
def test_overlapping_touch_batches_lock_in_identity_order(record_property, audit_enabled):
    # The same 200 identities, reversed by the second writer. Insertion order
    # deliberately differs from lexical identity order too.
    batch = [
        RelationshipTuple(
            ObjectRef("spec/doc", "1"), "viewer", SubjectRef.of("spec/person", str(i))
        )
        for i in range(200)
    ]
    with security_world(ZED), override_settings(REBAC_AUDIT_ENABLED=audit_enabled):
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
        assert events.count() == (600 if audit_enabled else 0)
        assert events.filter(before__isnull=False).count() == (400 if audit_enabled else 0)
        assert events.values("target_repr").distinct().count() == (200 if audit_enabled else 0)


@pytest.mark.django_db(transaction=True)
@pytest.mark.slow
@pytest.mark.contract("WRITE.write-atomic", "AUDIT.follows-transaction", "AUDIT.tier3-mutation")
@pytest.mark.parametrize("pair", [("B", "a"), ("user_2", "user-1")], ids=["case", "punctuation"])
@pytest.mark.parametrize("padding", [99, 199])
@pytest.mark.parametrize("audit_enabled", [False, True])
def test_overlapping_touch_batches_use_binary_collation(
    pair, padding, record_property, audit_enabled
):
    first, second = sorted(pair, key=lambda value: value.encode("utf-8"))
    # The existing-row lock pass uses batches of at most 100. Writer 0
    # separates `first` and `second` at its 100th or 200th identity; writer 1
    # has both in its first batch. A locale ORDER BY can lock
    # `second` before `first`, forming a cycle across the batch boundary.
    subjects = [
        [
            first,
            second,
            *(f"0{i:03}" for i in range(padding)),
            *(f"z0{i:03}" for i in range(padding)),
        ],
        [first, second, *(f"z1{i:03}" for i in range(2 * padding))],
    ]

    def tuples(ids):
        return [
            RelationshipTuple(
                ObjectRef("spec/doc", "1"), "viewer", SubjectRef.of("spec/person", id_)
            )
            for id_ in ids
        ]

    with security_world(ZED), override_settings(REBAC_AUDIT_ENABLED=audit_enabled):
        write_relationships(tuples(sorted(set(subjects[0] + subjects[1]))))
        model = active_relationship_model()
        natural = list(
            model.objects.filter(subject_id__in=pair)
            .order_by("subject_id")
            .values_list("subject_id", flat=True)
        )
        record_property(
            "spec.identity_collation", f"database={natural!r}; binary={[first, second]!r}"
        )
        if connection.features.has_select_for_update:
            first_locked = Event()
            second_started = Event()
            second_locked = Event()

            def touch(index):
                db = connections["default"]
                met = False

                def meet(execute, sql, params, many, context):
                    nonlocal met
                    initial = not met and "FOR UPDATE" in sql and model._meta.db_table in sql
                    if initial:
                        met = True
                        if index == 1:
                            assert first_locked.wait(timeout=10)
                            second_started.set()
                    result = execute(sql, params, many, context)
                    if initial:
                        if index == 0:
                            first_locked.set()
                            assert second_started.wait(timeout=10)
                            # The second writer blocks on the shared row in
                            # either order. Give it time to take its preceding
                            # locks before the first writer starts batch two.
                            second_locked.wait(timeout=1)
                        else:
                            second_locked.set()
                    return result

                try:
                    with db.execute_wrapper(meet):
                        write_relationships(tuples(reversed(subjects[index])))
                finally:
                    db.close()

            with ThreadPoolExecutor(max_workers=2) as pool:
                jobs = [pool.submit(touch, index) for index in range(2)]
                for job in jobs:
                    job.result(timeout=30)
            record_property("spec.writer_overlap", "different batches, concurrent row locks")
        else:
            for ids in subjects:
                write_relationships(tuples(reversed(ids)))
            record_property("spec.writer_overlap", "serialized: backend has no row locks")
        identities = len(set(subjects[0] + subjects[1]))
        touched = sum(len(ids) for ids in subjects)
        assert model.objects.count() == identities
        events = PermissionAuditEvent.objects.filter(kind="rel.grant")
        assert events.count() == (identities + touched if audit_enabled else 0)
        assert events.filter(before__isnull=False).count() == (touched if audit_enabled else 0)
        assert events.values("target_repr").distinct().count() == (
            identities if audit_enabled else 0
        )


@pytest.mark.django_db(transaction=True)
@pytest.mark.slow
@pytest.mark.contract(
    *(
        ("WRITE.touch-lock-order",)
        if connection.vendor == "postgresql"
        else ("WRITE.innodb-retry",)
        if connection.vendor == "mysql"
        else ()
    ),
    "WRITE.audited-delete-chunks",
    "AUDIT.master-switch",
)
@pytest.mark.parametrize("audit_enabled", [False, True])
@pytest.mark.parametrize("operation", ["cleanup", "filter-delete"])
def test_delete_racing_touch_keeps_identity_lock_order(operation, audit_enabled, record_property):
    # The identity in TOUCH's second lock batch is first in physical insertion
    # order. A bare DELETE can lock it before waiting on TOUCH's first batch.
    subjects = ["p100", *(f"p{i:03d}" for i in range(100))]
    tuples = [
        RelationshipTuple(
            ObjectRef("spec/doc", "1"), "viewer", SubjectRef.of("spec/person", subject)
        )
        for subject in subjects
    ]
    with security_world(ZED), override_settings(REBAC_AUDIT_ENABLED=audit_enabled):
        with system_context(reason="delete race fixture"):
            Doc.objects.create(pk=1)
        for tuple_ in tuples:
            backend().write_relationships([tuple_])
        model = active_relationship_model()
        table = model._meta.db_table
        first_locked = Event()
        delete_started = Event()
        delete_finished = Event()

        def touch():
            db = connections["default"]

            def pause(execute, sql, params, many, context):
                result = execute(sql, params, many, context)
                if "FOR UPDATE" in sql and table in sql and not first_locked.is_set():
                    first_locked.set()
                    assert delete_started.wait(timeout=10)
                    # Let DELETE acquire its preceding locks. A correctly
                    # ordered delete waits on the first identity instead.
                    delete_finished.wait(timeout=1)
                return result

            try:
                with db.execute_wrapper(pause):
                    write_relationships(tuples)
            finally:
                db.close()

        def remove():
            db = connections["default"]
            if db.vendor == "postgresql":
                # A heap scan is a valid DELETE plan. Select it for this
                # connection so the race doesn't depend on table statistics
                # accidentally choosing an index with a compatible order.
                options = dict(db.settings_dict["OPTIONS"])
                options["options"] = (
                    options.get("options", "") + " -c enable_indexscan=off -c enable_bitmapscan=off"
                )
                db.settings_dict = {**db.settings_dict, "OPTIONS": options}

            def rendezvous(execute, sql, params, many, context):
                if table in sql and ("FOR UPDATE" in sql or sql.startswith("DELETE")):
                    delete_started.set()
                return execute(sql, params, many, context)

            try:
                if db.features.has_select_for_update:
                    assert first_locked.wait(timeout=10)
                with system_context(reason="delete race"), db.execute_wrapper(rendezvous):
                    if operation == "cleanup":
                        Doc._base_manager.get(pk=1).delete()
                    else:
                        delete_relationships(
                            RelationshipFilter(resource_type="spec/doc", resource_id="1")
                        )
            finally:
                delete_finished.set()
                db.close()

        revoke_rounds = 1
        grant_before = True
        if connection.vendor == "postgresql":
            with ThreadPoolExecutor(max_workers=2) as pool:
                jobs = [pool.submit(touch), pool.submit(remove)]
                for job in jobs:
                    job.result(timeout=30)
            record_property("spec.delete_touch_overlap", "PostgreSQL ordered row locks")
        elif connection.vendor == "mysql":
            # Requires innodb_deadlock_detect=ON (the default). With it off,
            # InnoDB reports a lock-wait timeout (1205), not a victim (1213).
            victims = []
            with ThreadPoolExecutor(max_workers=2) as pool:
                jobs = {"touch": pool.submit(touch), "delete": pool.submit(remove)}
                for owner, job in jobs.items():
                    try:
                        job.result(timeout=30)
                    except OperationalError as exc:
                        assert exc.args[0] == 1213, exc
                        victims.append(owner)
            assert len(victims) <= 1
            events = PermissionAuditEvent.objects
            if victims:
                victim = victims[0]
                # Observe the committed winner before retrying: the victim
                # leaves neither partial tuple changes nor partial audit rows.
                deleted = victim == "touch"
                assert model.objects.count() == (0 if deleted else 101)
                assert Doc._base_manager.filter(pk=1).exists() == (
                    not deleted or operation == "filter-delete"
                )
                assert events.filter(kind="rel.grant").count() == (
                    101 if audit_enabled and not deleted else 0
                )
                assert events.filter(kind="rel.revoke").count() == (
                    101 if audit_enabled and deleted else 0
                )
                if victim == "delete":
                    remove()
                else:
                    write_relationships(tuples)
                    assert model.objects.count() == 101
                    # A retried TOUCH after the committed delete creates fresh
                    # tuples. Retire them again: this is the serial history
                    # DELETE, TOUCH, DELETE, with one audit per committed edge.
                    delete_relationships(
                        RelationshipFilter(resource_type="spec/doc", resource_id="1")
                    )
                    revoke_rounds = 2
                    grant_before = False
            record_property("spec.delete_touch_overlap", f"InnoDB victim/retry: {victims}")
        else:
            write_relationships(tuples)
            remove()
            record_property("spec.delete_touch_overlap", "serialized: backend has no row locks")
        assert model.objects.count() == 0
        assert Doc._base_manager.filter(pk=1).exists() == (operation == "filter-delete")
        events = PermissionAuditEvent.objects
        assert events.filter(kind="rel.grant").count() == (101 if audit_enabled else 0)
        assert events.filter(kind="rel.grant", before__isnull=not grant_before).count() == (
            101 if audit_enabled else 0
        )
        assert events.filter(kind="rel.revoke").count() == (
            101 * revoke_rounds if audit_enabled else 0
        )
        if audit_enabled:
            grants = events.filter(kind="rel.grant")
            revokes = events.filter(kind="rel.revoke")
            assert grants.values("target_repr").distinct().count() == 101
            assert revokes.values("target_repr").distinct().count() == 101
            assert all(
                revokes.filter(target_repr=target).count() == revoke_rounds
                for target in grants.values_list("target_repr", flat=True)
            )


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("WRITE.touch-lock-order", "WRITE.write-atomic", "AUDIT.follows-transaction")
def test_new_before_existing_touch_batches_serialize(record_property):
    """A shared existing tuple serializes a batch before an earlier new insert."""
    if not connection.features.has_select_for_update:
        pytest.skip("Concurrent relationship row locks require PostgreSQL")

    def tuple_for(doc, person):
        return RelationshipTuple(
            ObjectRef("spec/doc", doc), "viewer", SubjectRef.of("spec/person", person)
        )

    new, existing = tuple_for("1", "a"), tuple_for("1", "b")
    # Intern every registry endpoint first. An endpoint insert must not hide
    # the relationship race by serializing the writers on RebacResource.
    auxiliary = tuple_for("2", "a")
    with security_world(ZED):
        write_relationships([existing, auxiliary])
        first_written, second_started, second_finished = Event(), Event(), Event()
        table = active_relationship_model()._meta.db_table

        def first():
            from django.db import transaction

            db = connections["default"]
            try:
                with transaction.atomic():
                    write_relationships([new, existing])
                    first_written.set()
                    assert second_started.wait(timeout=10)
                    # Let the second writer reach the database while X is
                    # uncommitted. Both the row-lock wait and the broken unique
                    # insert wait remain blocked until this transaction commits.
                    second_finished.wait(timeout=1)
            finally:
                first_written.set()
                db.close()

        def second():
            db = connections["default"]

            def entering(execute, sql, params, many, context):
                if table in sql and ("FOR UPDATE" in sql or sql.startswith("INSERT")):
                    second_started.set()
                return execute(sql, params, many, context)

            try:
                assert first_written.wait(timeout=10)
                with db.execute_wrapper(entering):
                    write_relationships([new, existing])
            finally:
                second_finished.set()
                db.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(first), pool.submit(second)]
            for job in jobs:
                job.result(timeout=30)
        assert active_relationship_model().objects.count() == 3
        events = PermissionAuditEvent.objects.filter(kind="rel.grant")
        assert events.count() == 6
        record_property("spec.existing_before_images", events.filter(before__isnull=False).count())
        record_property("spec.writer_overlap", "new a precedes existing b; both writers commit")


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("WRITE.write-atomic", "AUDIT.tier3-mutation", "AUDIT.follows-transaction")
@pytest.mark.parametrize("change", ["metadata", "replace", "move"])
def test_touch_rereads_later_identity_after_save_hook(change):
    """Earlier saves may change a later tuple's values, identity or primary key."""
    from dataclasses import replace
    from datetime import UTC, datetime

    from django.db.models.signals import post_save

    first, later = [
        RelationshipTuple(
            ObjectRef("spec/doc", "1"), "viewer", SubjectRef.of("spec/person", person)
        )
        for person in ("a", "b")
    ]
    changed = replace(later, expires_at=datetime(2099, 1, 1, tzinfo=UTC))
    schema = "use expiration\n" + ZED.replace(
        "relation viewer: spec/person",
        "relation viewer: spec/person | spec/person with expiration\n"
        "    relation other: spec/person",
    )
    with security_world(schema):
        write_relationships([first, later])
        model = active_relationship_model()
        first_pk = model.objects.get(subject_type="spec/person", subject_id="a").pk
        called = False

        def change_later(sender, instance, **kwargs):
            nonlocal called
            if instance.pk != first_pk or called:
                return
            called = True
            if change == "replace":
                delete_relationships(
                    RelationshipFilter(resource_type="spec/doc", resource_id="1", subject_id="b")
                )
            elif change == "move":
                row = model.objects.get(subject_type="spec/person", subject_id="b")
                row.relation = "other"
                row.save(update_fields=["relation"])
            write_relationships([changed])

        post_save.connect(change_later, sender=model, weak=False)
        try:
            write_relationships([first, later])
        finally:
            post_save.disconnect(change_later, sender=model)
        assert called
        stored = model.objects.get(relation="viewer", subject_type="spec/person", subject_id="b")
        assert stored.expires_at is None
        event = PermissionAuditEvent.objects.filter(
            kind="rel.grant", target_repr=str(later)
        ).latest("pk")
        assert event.before["expires_at"] == changed.expires_at.isoformat()
        assert event.after["expires_at"] is None
        assert model.objects.count() == (3 if change == "move" else 2)
