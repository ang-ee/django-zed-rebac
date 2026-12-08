"""Audit identifies the decided actor and ambient origin and follows writes."""

from io import StringIO

import pytest
from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.db import transaction
from django.test import override_settings
from hypothesis import given
from hypothesis import strategies as st

from rebac import (
    ObjectRef,
    PermissionDenied,
    RelationshipTuple,
    SubjectRef,
    actor_context,
    schema_changes,
    system_context,
    write_relationships,
)
from rebac.backends import reset_backend
from rebac.models import (
    PermissionAuditEvent,
    RebacResource,
    SchemaDefinition,
    SchemaOverride,
    SchemaPermission,
    SchemaRelation,
    active_relationship_model,
)
from spec.app.models import Doc
from spec.security import security_world
from spec.surfaces.library import observation_scope

ZED = """
definition spec/person { relation member: spec/person }
definition spec/doc {
    relation owner: spec/person | spec/person#member
    permission read = owner
    permission write = owner
    permission delete = owner
}
"""


def actors(row):
    return (
        SubjectRef.of(row.actor_subject_type, row.actor_subject_id, row.actor_subject_relation),
        SubjectRef.of(row.origin_subject_type, row.origin_subject_id, row.origin_subject_relation),
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract(
    "AUDIT.with-actor-actors",
    "AUDIT.denial-row",
    "AUDIT.queryset-bypass-entry",
    "AUDIT.instance-bypass",
)
@pytest.mark.slow
@given(st.integers(min_value=1, max_value=100), st.sampled_from(["", "member"]))
def test_decided_actor_and_ambient_origin(id_, relation):
    decided = SubjectRef.of("spec/person", str(id_), relation)
    origin = SubjectRef.of("spec/person", "origin")
    with security_world(ZED), override_settings(REBAC_AUDIT_BYPASSES=True):
        with system_context(reason="security fixture"):
            Doc.objects.create(pk=1)
        with actor_context(origin), observation_scope():
            instance = Doc.objects.with_actor(decided).sudo(reason="pinned read").get(pk=1)
            event = PermissionAuditEvent.objects.get(reason="pinned read")
            assert actors(event) == (origin, origin)
            instance.with_actor(decided).sudo(reason="pinned instance").check_access("read")
            event = PermissionAuditEvent.objects.get(reason="pinned instance")
            assert actors(event) == (decided, origin)
            with override_settings(REBAC_AUDIT_DENIALS=True):
                with pytest.raises(PermissionDenied):
                    instance.unsudo().save()
            event = PermissionAuditEvent.objects.filter(reason__startswith="denied:").get()
            assert actors(event) == (decided, origin)


def stored_policy():
    with schema_changes():
        SchemaDefinition.objects.create(resource_type="spec/person")
        definition = SchemaDefinition.objects.create(resource_type="spec/doc")
        SchemaRelation.objects.create(
            definition=definition, name="owner", allowed_subjects=[{"type": "spec/person"}]
        )
        permission = SchemaPermission.objects.create(
            definition=definition, name="read", expression="owner"
        )
    return permission


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("AUDIT.override-rows", "AUDIT.follows-transaction")
@pytest.mark.parametrize("method", ["save", "update", "bulk_update"])
def test_override_updates_record_stored_before_and_after(method):
    try:
        permission = stored_policy()
        override = SchemaOverride.objects.create(
            kind="tighten",
            target_ct=ContentType.objects.get_for_model(SchemaPermission),
            target_pk=permission.pk,
            expression="owner",
            reason="before",
        )
        actor = SubjectRef.of("spec/person", "editor")
        with actor_context(actor):
            if method == "save":
                override.reason = "after"
                override.expression = "owner + owner"  # excluded by update_fields
                override.save(update_fields=["reason"])
            elif method == "update":
                SchemaOverride.objects.filter(pk=override.pk).update(reason="after")
            else:
                override.reason = "after"
                SchemaOverride.objects.bulk_update([override], ["reason"], batch_size=1)
        row = PermissionAuditEvent.objects.get(kind=PermissionAuditEvent.KIND_OVERRIDE_UPDATE)
        assert row.before["reason"] == "before"
        assert row.after["reason"] == "after"
        assert row.before["expression"] == row.after["expression"] == "owner"
        assert actors(row) == (actor, actor)
        with transaction.atomic():
            SchemaOverride.objects.filter(pk=override.pk).update(reason="rolled back")
            transaction.set_rollback(True)
        assert (
            PermissionAuditEvent.objects.filter(
                kind=PermissionAuditEvent.KIND_OVERRIDE_UPDATE
            ).count()
            == 1
        )
    finally:
        reset_backend()


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("AUDIT.sync-row", "WRITE.schema-changes-block", "AUDIT.follows-transaction")
def test_policy_managers_emit_one_row_per_owner_transaction():
    try:
        actor = SubjectRef.of("spec/person", "editor")
        with actor_context(actor):
            permission = stored_policy()
        events = PermissionAuditEvent.objects.filter(kind=PermissionAuditEvent.KIND_SCHEMA_SYNC)
        assert events.count() == 1
        assert actors(events.get()) == (actor, actor)
        assert events.get().before["revision"] != events.get().after["revision"]
        with transaction.atomic():
            permission.expression = "owner + owner"
            permission.save()
            transaction.set_rollback(True)
        assert events.count() == 1
        SchemaPermission.objects.filter(pk=permission.pk).update(expression="(owner + owner)")
        assert events.count() == 2
    finally:
        reset_backend()


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract(
    "AUDIT.tier3-mutation", "WRITE.deleted-object-cleanup", "WRITE.cleanup-transactional"
)
def test_identity_cleanup_audits_deleted_tuples_and_rolls_back():
    with security_world(ZED):
        owner = SubjectRef.of("spec/person", "1")
        with system_context(reason="security fixture"):
            Doc.objects.create(pk=1)
        tup = RelationshipTuple(ObjectRef("spec/doc", "1"), "owner", owner)
        write_relationships([tup])
        with actor_context(owner):
            with transaction.atomic():
                Doc.objects.with_actor(owner).get(pk=1).delete()
                assert (
                    PermissionAuditEvent.objects.filter(
                        kind="rel.revoke", target_repr=str(tup)
                    ).count()
                    == 1
                )
                transaction.set_rollback(True)
            assert PermissionAuditEvent.objects.filter(kind="rel.revoke").count() == 0
            Doc.objects.with_actor(owner).get(pk=1).delete()
        assert not active_relationship_model().objects.exists()
        assert actors(PermissionAuditEvent.objects.get(kind="rel.revoke")) == (owner, owner)


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract(
    "AUDIT.sync-row",
    "AUDIT.tier3-mutation",
    "SCHEMA.prune-stale",
    "SCHEMA.sync-check",
    "SCHEMA.sync-publishes",
)
def test_sync_and_prune_audit_only_applied_changes(tmp_path, monkeypatch):
    path = tmp_path / "permissions.zed"
    path.write_text("""
definition spec/person {}
definition spec/item {
    relation viewer: spec/person
    permission read = viewer
}
""")
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(path), raising=False)
    actor = SubjectRef.of("spec/person", "operator")
    output = StringIO()
    try:
        with actor_context(actor):
            call_command("rebac", "sync", stdout=output)
            events = PermissionAuditEvent.objects.filter(
                kind="schema.sync", target_repr="rebac sync"
            )
            assert events.count() == 1
            generation = apps.get_model("rebac", "SchemaGeneration")
            before = generation.objects.get(pk=1).revision
            call_command("rebac", "sync", stdout=output)
            published = generation.objects.get(pk=1).revision
            assert published != before
            call_command("rebac", "sync", "--check", stdout=output)
            assert generation.objects.get(pk=1).revision == published
            assert events.count() == 1
            tup = RelationshipTuple(ObjectRef("spec/item", "1"), "viewer", actor)
            write_relationships([tup])
            path.write_text("definition spec/person {}\n")
            call_command("rebac", "sync", "--prune-stale", "--yes", stdout=output)
            assert events.count() == 2
            revoke = PermissionAuditEvent.objects.get(kind="rel.revoke")
            assert revoke.target_repr == str(tup)
            assert actors(revoke) == (actor, actor)
            assert not active_relationship_model().objects.exists()
    finally:
        reset_backend()


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("AUDIT.tier3-mutation", "AUDIT.follows-transaction")
def test_touch_audit_records_stored_metadata_before_and_after():
    from dataclasses import replace
    from datetime import UTC, datetime

    from spec.test_security_relationships import ZED as CAVEATED_ZED

    with security_world(CAVEATED_ZED):
        original = RelationshipTuple(
            ObjectRef("spec/item", "1"),
            "viewer",
            SubjectRef.of("spec/person", "1"),
            expires_at=datetime(2099, 1, 1, tzinfo=UTC),
        )
        write_relationships([original])
        changed = replace(
            original, caveat_name="first", caveat_context={"flag": False}, expires_at=None
        )
        write_relationships([changed])
        events = list(PermissionAuditEvent.objects.filter(kind="rel.grant").order_by("pk"))
        assert events[0].before is None
        assert events[0].after == {
            "caveat_name": "",
            "caveat_context": None,
            "expires_at": original.expires_at.isoformat(),
        }
        assert events[1].before == events[0].after
        assert events[1].after == {
            "caveat_name": "first",
            "caveat_context": {"flag": False},
            "expires_at": None,
        }


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("AUDIT.follows-transaction", "WRITE.write-atomic")
def test_relationship_audit_failure_rolls_back_touch():
    from django.db import connection

    def refuse_audit(execute, sql, params, many, context):
        if sql.startswith("INSERT INTO") and PermissionAuditEvent._meta.db_table in sql:
            raise RuntimeError("audit unavailable")
        return execute(sql, params, many, context)

    with security_world(ZED):
        with connection.execute_wrapper(refuse_audit):
            with pytest.raises(RuntimeError, match="audit unavailable"):
                write_relationships(
                    [
                        RelationshipTuple(
                            ObjectRef("spec/doc", "1"), "owner", SubjectRef.of("spec/person", "1")
                        )
                    ]
                )
        assert not active_relationship_model().objects.exists()
        assert not PermissionAuditEvent.objects.filter(kind="rel.grant").exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("WRITE.deleted-object-cleanup", "AUDIT.tier3-mutation")
def test_cleanup_audit_batches_identity_reads_and_inserts():
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    with security_world(ZED):
        with system_context(reason="bulk cleanup fixture"):
            doc = Doc.objects.create(pk=1)
        write_relationships(
            [
                RelationshipTuple(
                    ObjectRef("spec/doc", "1"), "owner", SubjectRef.of("spec/person", str(i))
                )
                for i in range(1, 26)
            ]
        )
        with system_context(reason="bulk cleanup"), CaptureQueriesContext(connection) as captured:
            doc.delete()
        events = PermissionAuditEvent.objects.filter(kind="rel.revoke")
        assert events.count() == 25
        assert all(
            row.before == {"caveat_name": "", "caveat_context": None, "expires_at": None}
            for row in events
        )
        audit_inserts = [
            q
            for q in captured.captured_queries
            if q["sql"].startswith("INSERT INTO")
            and PermissionAuditEvent._meta.db_table in q["sql"]
        ]
        assert len(audit_inserts) == 1
        # A registry cleanup must not lazy-load two identities per captured tuple.
        registry_reads = [
            q
            for q in captured.captured_queries
            if q["sql"].startswith("SELECT") and RebacResource._meta.db_table in q["sql"]
        ]
        assert len(registry_reads) <= 4


class SeparateAuditRouter:
    def db_for_write(self, model, **hints):
        return "audit" if model is PermissionAuditEvent else "default"


@pytest.mark.django_db(transaction=True, databases="__all__")
@pytest.mark.contract("AUDIT.follows-transaction", "SCHEMA.checks-silenced")
def test_audit_router_cannot_be_overridden_by_transaction_owner():
    from django.core.checks import run_checks
    from django.core.exceptions import ImproperlyConfigured

    from rebac import emit_audit_event

    with override_settings(DATABASE_ROUTERS=[SeparateAuditRouter()]):
        errors = [e for e in run_checks(databases=["default"]) if e.id == "rebac.E030"]
        assert any(e.id == "rebac.E030" for e in run_checks(databases=[]))
        assert errors and all("audit" in e.msg for e in errors)
        with pytest.raises(ImproperlyConfigured, match=r"rebac\.E030"):
            emit_audit_event("rel.grant", using="default", defer_to_commit=False)
    assert not PermissionAuditEvent.objects.exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("AUDIT.tier3-mutation", "AUDIT.follows-transaction")
def test_relationship_batches_capture_and_audit_in_bounded_statements(record_property):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from rebac import delete_relationships
    from rebac.types import RelationshipFilter

    with security_world(ZED):
        tuples = [
            RelationshipTuple(
                ObjectRef("spec/doc", str(i)), "owner", SubjectRef.of("spec/person", "1")
            )
            for i in range(1, 101)
        ]
        write_relationships(tuples)
        table = active_relationship_model()._meta.db_table
        with CaptureQueriesContext(connection) as writes:
            write_relationships(tuples)
        with CaptureQueriesContext(connection) as deletes:
            delete_relationships(RelationshipFilter(resource_type="spec/doc"))
        reads = [
            q
            for q in writes.captured_queries
            if q["sql"].startswith("SELECT") and table in q["sql"]
        ]
        assert len(reads) <= 112  # The backend's 100 point reads plus bounded batch work.
        counts = []
        for captured in (writes, deletes):
            inserts = [
                q
                for q in captured.captured_queries
                if q["sql"].startswith("INSERT INTO")
                and PermissionAuditEvent._meta.db_table in q["sql"]
            ]
            assert len(inserts) <= 3  # Includes SQLite's parameter-limited batches.
            counts.append(len(inserts))
        assert PermissionAuditEvent.objects.filter(kind="rel.revoke").count() == 100
        assert not active_relationship_model().objects.exists()
        record_property(
            "spec.relationship_batch", {"touch_reads": len(reads), "audit_inserts": counts}
        )


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("AUDIT.follows-transaction", "WRITE.write-atomic")
def test_audit_router_is_decided_once_per_batch_without_migration_probes():
    from rebac import delete_relationships, emit_audit_event
    from rebac.types import RelationshipFilter

    class RuntimeRouter:
        def __init__(self):
            self.audit_routes = 0

        def db_for_write(self, model, **hints):
            if model is PermissionAuditEvent:
                self.audit_routes += 1
            return "default"

        def allow_migrate(self, db, app_label, model_name=None, **hints):
            raise AssertionError("migration routing is only valid at startup")

    with security_world(ZED):
        route = RuntimeRouter()
        with override_settings(DATABASE_ROUTERS=[route]):
            write_relationships(
                [
                    RelationshipTuple(
                        ObjectRef("spec/doc", str(i)), "owner", SubjectRef.of("spec/person", "1")
                    )
                    for i in range(1, 26)
                ]
            )
            assert route.audit_routes == 1
            delete_relationships(RelationshipFilter(resource_type="spec/doc"))
            assert route.audit_routes == 2
            emit_audit_event("rel.grant", defer_to_commit=False)
            assert route.audit_routes == 3
        assert PermissionAuditEvent.objects.filter(kind="rel.revoke").count() == 25


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("WRITE.write-atomic", "AUDIT.follows-transaction")
def test_disjoint_relationship_writers_do_not_lock_shared_identities(record_property):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import connection, connections

    zed = "definition spec/person {} definition spec/item { relation viewer: spec/person }"
    batches = [
        [
            RelationshipTuple(
                ObjectRef("spec/item", str(resource)),
                "viewer",
                SubjectRef.of("spec/person", subject),
            )
            for resource, subject in batch
        ]
        for batch in (((1, "a"), (2, "b")), ((3, "b"), (4, "a")))
    ]
    with security_world(zed):
        write_relationships([tup for batch in batches for tup in batch])
        table = active_relationship_model()._meta.db_table
        if connection.features.has_select_for_update:
            barrier = Barrier(2)

            def touch(batch):
                db = connections["default"]
                met = False

                def rendezvous(execute, sql, params, many, context):
                    nonlocal met
                    result = execute(sql, params, many, context)
                    if not met and "FOR UPDATE" in sql and table in sql:
                        met = True
                        # Each writer must be able to capture its disjoint rows
                        # while the other holds its locks. No SQL is authored here.
                        barrier.wait(timeout=5)
                    return result

                try:
                    with db.execute_wrapper(rendezvous):
                        write_relationships(batch)
                finally:
                    db.close()

            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(touch, batch) for batch in batches]
                for future in futures:
                    future.result(timeout=15)
            record_property("spec.writer_overlap", "concurrent row locks")
        else:
            # SQLite has a single writer rather than row locks. Exercise the same
            # disjoint mutation contract sequentially; no vendor is switched here.
            for batch in batches:
                write_relationships(batch)
            record_property("spec.writer_overlap", "serialized: backend has no row locks")
        assert active_relationship_model().objects.count() == 4
        assert PermissionAuditEvent.objects.filter(kind="rel.grant").count() == 8
