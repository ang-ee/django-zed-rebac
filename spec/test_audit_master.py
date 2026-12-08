"""The master switch removes audit work without changing the operation."""

from contextlib import ExitStack
from dataclasses import replace
from datetime import UTC, datetime
from io import StringIO

import pytest
from asgiref.sync import async_to_sync
from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.core.checks import Warning, run_checks
from django.core.management import call_command
from django.db import connection, transaction
from django.db.models import Exists, OuterRef
from django.db.models.signals import post_init, post_save
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from rebac import (
    ObjectRef,
    PermissionDenied,
    RelationshipTuple,
    SchemaError,
    SubjectRef,
    actor_context,
    aemit_audit_event,
    app_settings,
    asudo,
    asystem_context,
    backend,
    delete_relationship,
    delete_relationships,
    emit_audit_event,
    is_sudo,
    sudo,
    system_context,
    write_relationships,
)
from rebac.backends import reset_backend
from rebac.models import (
    PermissionAuditEvent,
    SchemaOverride,
    SchemaPermission,
    active_relationship_model,
)
from rebac.types import RelationshipFilter
from spec.app.models import Doc
from spec.security import security_world
from spec.test_security_audit import ZED, SeparateAuditRouter, stored_policy

pytestmark = pytest.mark.django_db(transaction=True)
ACTOR = SubjectRef.of("spec/person", "alice")
OTHER = SubjectRef.of("spec/person", "bob")
TUPLE = RelationshipTuple(ObjectRef("spec/doc", "1"), "owner", ACTOR)
EXPIRING_ZED = "use expiration\n" + ZED.replace(
    "relation owner: spec/person |", "relation owner: spec/person with expiration | spec/person |"
)


def audit_statements(captured):
    return [q for q in captured if PermissionAuditEvent._meta.db_table in q["sql"]]


def assert_audit(enabled, captured, kinds):
    assert list(PermissionAuditEvent.objects.order_by("pk").values_list("kind", flat=True)) == (
        kinds if enabled else []
    )
    if not enabled:
        assert not audit_statements(captured)


@pytest.mark.contract("AUDIT.master-switch", "AUDIT.master-runtime")
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("deferred", [False, True])
def test_explicit_emitters(enabled, asynchronous, deferred):
    with override_settings(REBAC_AUDIT_ENABLED=enabled), actor_context(ACTOR):
        with CaptureQueriesContext(connection) as captured:
            if asynchronous:
                async_to_sync(aemit_audit_event)(
                    "schema.sync", reason="explicit", defer_to_commit=deferred
                )
            else:
                emit_audit_event("schema.sync", reason="explicit", defer_to_commit=deferred)
        assert_audit(enabled, captured, ["schema.sync"])
        if enabled:
            row = PermissionAuditEvent.objects.get()
            assert row.reason == "explicit"
            assert row.origin_subject_id == ACTOR.subject_id


@pytest.mark.contract("AUDIT.master-runtime")
@pytest.mark.parametrize("asynchronous", [False, True])
def test_deferred_emission_observes_switch_at_commit(asynchronous):
    emit = async_to_sync(aemit_audit_event) if asynchronous else emit_audit_event
    with (
        override_settings(REBAC_AUDIT_ENABLED=False),
        CaptureQueriesContext(connection) as captured,
    ):
        with transaction.atomic():
            with override_settings(REBAC_AUDIT_ENABLED=True):
                emit("schema.sync", reason="queued on")
        with override_settings(REBAC_AUDIT_ENABLED=True), transaction.atomic():
            with override_settings(REBAC_AUDIT_ENABLED=False):
                emit("schema.sync", reason="called off")
    assert_audit(False, captured, [])
    with override_settings(REBAC_AUDIT_ENABLED=True):
        emit("schema.sync", reason="next write")
    assert PermissionAuditEvent.objects.get().reason == "next write"


@pytest.mark.contract("AUDIT.master-switch", "AUDIT.master-precedence", "ENF.allow-sudo-false")
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize(
    "entry",
    [
        "sudo",
        "system",
        "asudo",
        "asystem",
        "queryset",
        "system-queryset",
        "instance",
        "embedded",
        "captured",
        "denial",
    ],
)
def test_bypasses_and_denials(enabled, entry):
    with security_world(ZED):
        with system_context(reason="fixture"):
            doc = Doc.objects.create(pk=1)
        with (
            override_settings(
                REBAC_AUDIT_ENABLED=enabled, REBAC_AUDIT_BYPASSES=True, REBAC_AUDIT_DENIALS=True
            ),
            actor_context(ACTOR),
        ):
            with CaptureQueriesContext(connection) as captured:
                if entry in {"sudo", "system"}:
                    context = sudo if entry == "sudo" else system_context
                    with context(reason="probe"):
                        assert is_sudo() and Doc.objects.count() == 1
                elif entry in {"asudo", "asystem"}:

                    async def read():
                        context = asudo if entry == "asudo" else asystem_context
                        async with context(reason="probe"):
                            assert is_sudo() and await Doc.objects.acount() == 1

                    async_to_sync(read)()
                elif entry in {"queryset", "system-queryset"}:
                    qs = (
                        Doc.objects.sudo(reason="probe")
                        if entry == "queryset"
                        else Doc.objects.system_context(reason="probe")
                    )
                    assert qs.count() == 1
                    assert qs.update(label="changed") == 1
                elif entry == "instance":
                    doc.with_actor(ACTOR).sudo(reason="probe")
                    assert doc.check_access("write").allowed
                    doc.label = "changed"
                    doc.save(update_fields=["label"])
                elif entry == "embedded":
                    inner = Doc.objects.sudo(reason="probe").filter(pk=OuterRef("pk"))
                    assert list(
                        Doc._base_manager.annotate(visible=Exists(inner)).values_list(
                            "visible", flat=True
                        )
                    ) == [True]
                elif entry == "captured":
                    with sudo(reason="probe"):
                        qs = Doc.objects.scoped()
                    assert qs.count() == 1
                else:
                    doc.with_actor(ACTOR).label = "refused"
                    with pytest.raises(PermissionDenied):
                        doc.save(update_fields=["label"])
            assert_audit(
                enabled,
                captured,
                ["rel.grant"]
                if entry == "denial"
                else ["sudo.bypass"] * (2 if entry == "captured" else 1),
            )
            assert not is_sudo()
            assert Doc.objects.count() == 0
            stored = Doc._base_manager.get(pk=1)
            assert stored.label == (
                "changed" if entry in {"queryset", "system-queryset", "instance"} else ""
            )


@pytest.mark.contract("AUDIT.master-switch", "AUDIT.master-no-capture", "WRITE.write-atomic")
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("operation", ["grant", "touch", "delete", "filter-delete", "cleanup"])
def test_relationship_mutations(enabled, operation):
    with security_world(EXPIRING_ZED):
        with system_context(reason="fixture"):
            doc = Doc.objects.create(pk=1)
        # Keep a neighbouring identity to prove cleanup and exact matching.
        neighbour = replace(TUPLE, resource=ObjectRef("spec/doc", "2"), subject=OTHER)
        backend().write_relationships([neighbour] + ([] if operation == "grant" else [TUPLE]))
        changed = replace(TUPLE, expires_at=datetime(2099, 1, 1, tzinfo=UTC))
        model = active_relationship_model()
        saved = []

        def remember(sender, instance, **kwargs):
            saved.append(str(instance))

        post_save.connect(remember, sender=model)
        try:
            with (
                override_settings(REBAC_AUDIT_ENABLED=enabled),
                actor_context(ACTOR),
                CaptureQueriesContext(connection) as captured,
            ):
                if operation in {"grant", "touch"}:
                    write_relationships([changed])
                elif operation == "delete":
                    delete_relationship(replace(TUPLE, expires_at=changed.expires_at))
                elif operation == "filter-delete":
                    delete_relationships(
                        RelationshipFilter(resource_type="spec/doc", resource_id="1")
                    )
                else:
                    doc.with_actor(ACTOR).delete()
        finally:
            post_save.disconnect(remember, sender=model)
        writing = operation in {"grant", "touch"}
        assert_audit(enabled, captured, ["rel.grant" if writing else "rel.revoke"])
        assert set(str(row) for row in model.objects.all()) == (
            {str(neighbour), str(changed)} if writing else {str(neighbour)}
        )
        assert saved == ([str(changed)] if writing else [])
        assert (
            backend().check_access(subject=ACTOR, action="read", resource=TUPLE.resource).allowed
            is writing
        )
        if writing:
            assert model.objects.filter(resource_id="1").get().expires_at == changed.expires_at


@pytest.mark.contract("AUDIT.master-switch", "AUDIT.override-rows", "AUDIT.sync-row")
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize(
    "operation",
    [
        "create",
        "bulk-create",
        "save",
        "update",
        "bulk-update",
        "delete",
        "queryset-delete",
        "cascade",
    ],
)
def test_override_mutations(enabled, operation):
    try:
        permission = stored_policy()
        values = dict(
            kind="tighten",
            target_ct=ContentType.objects.get_for_model(SchemaPermission),
            target_pk=permission.pk,
            expression="owner",
            reason="before",
        )
        row = SchemaOverride(**values)
        if operation not in {"create", "bulk-create"}:
            row.save()
        PermissionAuditEvent.objects.all().delete()
        with (
            override_settings(REBAC_AUDIT_ENABLED=enabled),
            CaptureQueriesContext(connection) as captured,
        ):
            if operation == "bulk-create":
                SchemaOverride.objects.bulk_create([row])
            elif operation in {"create", "save"}:
                row.reason = "after"
                row.save()
            elif operation == "update":
                SchemaOverride.objects.filter(pk=row.pk).update(reason="after")
            elif operation == "bulk-update":
                row.reason = "after"
                SchemaOverride.objects.bulk_update([row], ["reason"])
            elif operation == "delete":
                row.delete()
            elif operation == "queryset-delete":
                SchemaOverride.objects.filter(pk=row.pk).delete()
            else:
                row.target_ct.delete()
        deleted = operation in {"delete", "queryset-delete", "cascade"}
        kind = (
            "override.delete"
            if deleted
            else "override.create"
            if operation in {"create", "bulk-create"}
            else "override.update"
        )
        assert_audit(enabled, captured, [kind, "schema.sync"])
        assert SchemaOverride.objects.exists() is not deleted
        if not deleted:
            assert SchemaOverride.objects.get().reason == (
                "before" if operation == "bulk-create" else "after"
            )
    finally:
        reset_backend()


@pytest.mark.contract(
    "AUDIT.master-switch", "WRITE.override-undefined-name", "AUDIT.policy-write-row"
)
@pytest.mark.parametrize("enabled", [False, True])
def test_policy_validation_and_publication_are_unchanged(enabled):
    try:
        with (
            override_settings(REBAC_AUDIT_ENABLED=enabled),
            CaptureQueriesContext(connection) as captured,
        ):
            permission = stored_policy()
        assert_audit(enabled, captured, ["schema.sync"])
        PermissionAuditEvent.objects.all().delete()
        values = dict(
            kind="tighten",
            target_ct=ContentType.objects.get_for_model(SchemaPermission),
            target_pk=permission.pk,
            expression="missing",
            reason="invalid",
        )
        with (
            override_settings(REBAC_AUDIT_ENABLED=enabled),
            CaptureQueriesContext(connection) as captured,
        ):
            with pytest.raises(SchemaError):
                SchemaOverride.objects.bulk_create([SchemaOverride(**values)])
        assert not SchemaOverride.objects.exists()
        if not enabled:
            assert not audit_statements(captured)
    finally:
        reset_backend()


@pytest.mark.contract("AUDIT.master-switch", "SCHEMA.prune-stale", "AUDIT.sync-row")
@pytest.mark.parametrize("enabled", [False, True])
def test_sync_and_prune(enabled, tmp_path, monkeypatch):
    source = tmp_path / "permissions.zed"
    source.write_text(ZED)
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    try:
        with (
            override_settings(REBAC_AUDIT_ENABLED=enabled),
            CaptureQueriesContext(connection) as created,
        ):
            call_command("rebac", "sync", stdout=StringIO())
        assert_audit(enabled, created, ["schema.sync"])
        backend().write_relationships([TUPLE])
        PermissionAuditEvent.objects.all().delete()
        source.write_text("definition spec/person {}\n")
        with (
            override_settings(REBAC_AUDIT_ENABLED=enabled),
            CaptureQueriesContext(connection) as pruned,
        ):
            call_command("rebac", "sync", "--prune-stale", "--yes", stdout=StringIO())
        assert_audit(enabled, pruned, ["rel.revoke", "schema.sync"])
        assert not active_relationship_model().objects.exists()
    finally:
        reset_backend()


@pytest.mark.contract("AUDIT.master-runtime", "AUDIT.bypass-setting")
def test_next_write_observes_master_and_disabled_entry_is_not_consumed():
    assert app_settings.REBAC_AUDIT_ENABLED is True
    with security_world(ZED), override_settings(REBAC_AUDIT_BYPASSES=True), actor_context(ACTOR):
        qs = Doc.objects.sudo(reason="shared")
        for enabled in [False, True, False]:
            with (
                override_settings(REBAC_AUDIT_ENABLED=enabled),
                CaptureQueriesContext(connection) as captured,
            ):
                qs.count()
                write_relationships([TUPLE])
            if not enabled:
                assert not audit_statements(captured)
        assert list(PermissionAuditEvent.objects.order_by("pk").values_list("kind", flat=True)) == [
            "sudo.bypass",
            "rel.grant",
        ]


@pytest.mark.contract("AUDIT.master-type")
@pytest.mark.parametrize("malformed", ["False", 0, None])
@pytest.mark.django_db(transaction=True, databases="__all__")
def test_malformed_master_is_on_and_reports_e028(malformed):
    with override_settings(REBAC_AUDIT_ENABLED=malformed):
        assert app_settings.REBAC_AUDIT_ENABLED is True
        issues = run_checks(tags=["rebac"], databases=["default"])
        assert any(
            issue.id == "rebac.E028" and "REBAC_AUDIT_ENABLED" in issue.msg for issue in issues
        )
        emit_audit_event("schema.sync", defer_to_commit=False)
    assert PermissionAuditEvent.objects.count() == 1


@pytest.mark.contract("AUDIT.master-precedence", "SCHEMA.W019")
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize(
    "bypasses,denials", [(False, False), (True, False), (False, True), (True, True)]
)
@pytest.mark.django_db(transaction=True, databases="__all__")
def test_specific_switch_warnings(enabled, bypasses, denials):
    with override_settings(
        REBAC_AUDIT_ENABLED=enabled, REBAC_AUDIT_BYPASSES=bypasses, REBAC_AUDIT_DENIALS=denials
    ):
        warnings = [
            issue
            for issue in run_checks(tags=["rebac"], databases=["default"])
            if issue.id == "rebac.W019"
        ]
    expected = (
        []
        if enabled
        else [
            name
            for name, on in [("REBAC_AUDIT_BYPASSES", bypasses), ("REBAC_AUDIT_DENIALS", denials)]
            if on
        ]
    )
    assert [issue.obj for issue in warnings] == expected
    assert all(isinstance(issue, Warning) and "has no effect" in issue.msg for issue in warnings)


@pytest.mark.contract("SCHEMA.E030", "AUDIT.master-switch")
@pytest.mark.django_db(transaction=True, databases="__all__")
def test_audit_routing_is_irrelevant_while_off():
    with (
        security_world(ZED),
        override_settings(
            DATABASE_ROUTERS=[SeparateAuditRouter()],
            REBAC_AUDIT_BYPASSES=True,
            REBAC_AUDIT_DENIALS=True,
        ),
    ):
        for enabled in [True, False, True]:
            with override_settings(REBAC_AUDIT_ENABLED=enabled):
                errors = [
                    issue
                    for issue in run_checks(tags=["rebac"], databases=["default"])
                    if issue.id == "rebac.E030"
                ]
                assert bool(errors) is enabled
                if not enabled:
                    with CaptureQueriesContext(connection) as captured:
                        emit_audit_event("schema.sync", using="default")
                        async_to_sync(aemit_audit_event)("schema.sync", using="default")
                        write_relationships([TUPLE])
                        with sudo(reason="no audit router"):
                            Doc.objects.sudo(reason="query").count()
                        permission = stored_policy()
                        assert permission.name == "read"
                    assert_audit(False, captured, [])


@pytest.mark.contract("AUDIT.master-no-capture", "AUDIT.master-switch")
@pytest.mark.parametrize("operation", ["cleanup", "touch"])
def test_audit_only_captures_and_statements_are_removed(operation, record_property):
    costs = {}
    for enabled in [True, False]:
        with security_world(ZED), system_context(reason="capture fixture"):
            doc = Doc.objects.create(pk=1)
            tuples = [
                replace(TUPLE, subject=SubjectRef.of("spec/person", str(i))) for i in range(25)
            ]
            backend().write_relationships(tuples)
            model = active_relationship_model()
            loaded = []

            def remember(sender, instance, loaded=loaded, **kwargs):
                loaded.append(instance)

            post_init.connect(remember, sender=model)
            try:
                with (
                    override_settings(REBAC_AUDIT_ENABLED=enabled),
                    CaptureQueriesContext(connection) as captured,
                ):
                    if operation == "cleanup":
                        doc.delete()
                    else:
                        write_relationships(tuples)
            finally:
                post_init.disconnect(remember, sender=model)
            costs[str(enabled)] = {
                "statements": len(captured),
                "audit_statements": len(audit_statements(captured)),
                "materialized_relationships": len(loaded),
                "metadata_reads": sum(
                    query["sql"].lstrip("(").startswith(("SELECT", "WITH"))
                    and model._meta.db_table in query["sql"]
                    and "caveat_context" in query["sql"]
                    for query in captured
                ),
            }
            if not enabled:
                assert not audit_statements(captured)
                assert not PermissionAuditEvent.objects.exists()
                if operation == "cleanup":
                    assert not loaded
    assert costs["False"]["statements"] < costs["True"]["statements"]
    # Stored audit metadata may be projected directly, without constructing
    # model instances. Observe the omitted reads, not an ORM hydration strategy.
    assert costs["False"]["metadata_reads"] < costs["True"]["metadata_reads"]
    assert (
        costs["False"]["materialized_relationships"] <= costs["True"]["materialized_relationships"]
    )
    record_property(f"spec.audit_{operation}", costs)


@pytest.mark.contract("AUDIT.master-runtime", "AUDIT.override-rows", "AUDIT.policy-write-row")
@pytest.mark.parametrize("enabled", [False, True])
def test_override_save_keeps_one_audit_decision(enabled):
    try:
        permission = stored_policy()
        row = SchemaOverride.objects.create(
            kind="tighten",
            target_ct=ContentType.objects.get_for_model(SchemaPermission),
            target_pk=permission.pk,
            expression="owner",
            reason="before",
        )
        PermissionAuditEvent.objects.all().delete()
        with override_settings(REBAC_AUDIT_ENABLED=enabled), ExitStack() as changes:

            def flip(sender, **kwargs):
                changes.enter_context(override_settings(REBAC_AUDIT_ENABLED=not enabled))

            post_save.connect(flip, sender=SchemaOverride)
            try:
                with CaptureQueriesContext(connection) as captured:
                    row.reason = "after"
                    row.save()
            finally:
                post_save.disconnect(flip, sender=SchemaOverride)
            assert_audit(enabled, captured, ["override.update", "schema.sync"])
            if enabled:
                event = PermissionAuditEvent.objects.get(kind="override.update")
                assert event.before["reason"] == "before"
                assert event.after["reason"] == "after"
            PermissionAuditEvent.objects.all().delete()
            with CaptureQueriesContext(connection) as captured:
                row.reason = "next write"
                row.save()
            assert_audit(not enabled, captured, ["override.update", "schema.sync"])
            if not enabled:
                event = PermissionAuditEvent.objects.get(kind="override.update")
                assert event.before["reason"] == "after"
                assert event.after["reason"] == "next write"
    finally:
        reset_backend()


@pytest.mark.contract("AUDIT.master-runtime", "AUDIT.tier3-mutation")
@pytest.mark.parametrize("enabled", [False, True])
def test_touch_keeps_one_audit_decision(enabled):
    with security_world(EXPIRING_ZED):
        backend().write_relationships([TUPLE])
        model = active_relationship_model()
        changed = replace(TUPLE, expires_at=datetime(2099, 1, 1, tzinfo=UTC))
        with override_settings(REBAC_AUDIT_ENABLED=enabled), ExitStack() as changes:

            def flip(sender, **kwargs):
                changes.enter_context(override_settings(REBAC_AUDIT_ENABLED=not enabled))

            post_save.connect(flip, sender=model)
            try:
                with CaptureQueriesContext(connection) as captured:
                    write_relationships([changed])
            finally:
                post_save.disconnect(flip, sender=model)
            assert_audit(enabled, captured, ["rel.grant"])
            if enabled:
                event = PermissionAuditEvent.objects.get()
                assert event.before["expires_at"] is None
                assert event.after["expires_at"] == changed.expires_at.isoformat()
            assert model.objects.get().expires_at == changed.expires_at
            PermissionAuditEvent.objects.all().delete()
            with CaptureQueriesContext(connection) as captured:
                write_relationships([TUPLE])
            assert_audit(not enabled, captured, ["rel.grant"])
            assert model.objects.get().expires_at is None


@pytest.mark.contract("SCHEMA.W019", "SCHEMA.E028")
@pytest.mark.parametrize("name", ["REBAC_AUDIT_BYPASSES", "REBAC_AUDIT_DENIALS"])
@pytest.mark.parametrize("value", ["False", 0, None])
@pytest.mark.django_db(transaction=True, databases="__all__")
def test_malformed_specific_switch_warning_describes_effective_value(name, value):
    with override_settings(REBAC_AUDIT_ENABLED=False, **{name: value}):
        issues = run_checks(tags=["rebac"], databases=["default"])
    assert any(issue.id == "rebac.E028" and name in issue.msg for issue in issues)
    warning = next(issue for issue in issues if issue.id == "rebac.W019" and issue.obj == name)
    assert f"{name} is read as True" in warning.msg
    assert "has no effect" in warning.msg
