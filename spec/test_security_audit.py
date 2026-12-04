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
    with security_world(ZED):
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
    "AUDIT.sync-row", "AUDIT.tier3-mutation", "SCHEMA.prune-stale", "SCHEMA.sync-check"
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
            call_command("rebac", "sync", stdout=output)
            call_command("rebac", "sync", "--check", stdout=output)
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
