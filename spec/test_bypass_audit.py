"""Opt-in bypass rows change audit volume, never bypass authority."""

import pickle
from contextlib import contextmanager
from threading import current_thread, main_thread

import pytest
from asgiref.sync import async_to_sync
from django.contrib.contenttypes.models import ContentType
from django.core.checks import run_checks
from django.db import connection, connections, transaction
from django.db.backends.signals import connection_created
from django.db.models import Exists, OuterRef, Subquery
from django.http import JsonResponse
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from rest_framework.authentication import SessionAuthentication
from rest_framework.test import APIClient

from rebac import (
    ObjectRef,
    PermissionDenied,
    RebacError,
    RelationshipTuple,
    SubjectRef,
    actor_context,
    app_settings,
    asudo,
    asystem_context,
    current_actor,
    current_sudo_reason,
    delete_relationship,
    evaluator_scope,
    is_sudo,
    sudo,
    system_context,
    to_subject_ref,
    write_relationships,
)
from rebac.audit import AuditConfirmation
from rebac.models import PermissionAuditEvent
from spec.app.models import Doc
from spec.databases import close_worker_connections
from spec.security import security_world
from spec.security_views import PlainAPI
from spec.test_security_audit import ZED, actors
from spec.test_security_drf import ZED as HTTP_ZED
from spec.test_security_drf import identities, routed

pytestmark = pytest.mark.django_db(transaction=True)
ORIGIN = SubjectRef.of("spec/person", "origin", "member")
DECIDED = SubjectRef.of("spec/person", "decided", "member")


@pytest.fixture(scope="session")
def bypass_worker_connections(django_db_setup):
    # Sync bypass blocks reached from async code retain a worker connection for
    # the process lifetime. Close its public DB-API handle before pytest drops
    # the database, after every test has finished using that worker.
    opened = []
    sender = type(connections["default"])

    def remember(sender, connection, **kwargs):
        if current_thread() is not main_thread() and connection not in opened:
            opened.append(connection)

    connection_created.connect(remember, sender=sender)
    try:
        yield
    finally:
        connection_created.disconnect(remember, sender=sender)
        close_worker_connections(opened)


@contextmanager
def world():
    with security_world(ZED):
        with system_context(reason="fixture"):
            Doc.objects.create(pk=1)
            Doc.objects.create(pk=2)
        yield


def bypass_rows(reason=None):
    rows = PermissionAuditEvent.objects.filter(kind="sudo.bypass")
    return rows if reason is None else rows.filter(reason=reason)


def assert_rows(enabled, count=1, *, actor=ORIGIN, reason="probe"):
    rows = list(bypass_rows(reason))
    assert len(rows) == (count if enabled else 0)
    assert all(actors(row) == (actor, ORIGIN) for row in rows)


async def async_block(kind, **kwargs):
    if kind in {"asudo", "asystem_context"}:
        context = asudo if kind == "asudo" else asystem_context
        async with context(**kwargs):
            assert is_sudo()
            assert current_actor() == ORIGIN
            assert await Doc.objects.acount() == 2
    else:
        context = sudo if kind == "sudo-in-async" else system_context
        with context(**kwargs):
            assert is_sudo()
            assert current_actor() == ORIGIN
            assert await Doc.objects.acount() == 2


@pytest.mark.contract("AUDIT.bypass-setting", "AUDIT.block-bypass", "AUDIT.with-actor-actors")
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize(
    "entry",
    ["sudo", "system_context", "asudo", "asystem_context", "sudo-in-async", "system-in-async"],
)
def test_block_entry_points(enabled, entry, bypass_worker_connections):
    with world(), override_settings(REBAC_AUDIT_BYPASSES=enabled), actor_context(ORIGIN):
        assert Doc.objects.count() == 0
        if entry in {"sudo", "system_context"}:
            context = sudo if entry == "sudo" else system_context
            with context(reason="probe"):
                assert is_sudo() and current_actor() == ORIGIN
                assert Doc.objects.count() == 2
                assert_rows(enabled)
        else:
            async_to_sync(async_block)(entry, reason="probe")
        assert_rows(enabled)
        assert not is_sudo() and current_actor() == ORIGIN
        assert Doc.objects.count() == 0


@pytest.mark.contract(
    "AUDIT.bypass-setting", "AUDIT.queryset-bypass-entry", "AUDIT.with-actor-actors"
)
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("entry", ["sudo", "system_context"])
@pytest.mark.parametrize("operation", ["read", "async-read", "update", "delete"])
def test_queryset_entry_points(enabled, entry, operation):
    with world(), override_settings(REBAC_AUDIT_BYPASSES=enabled), actor_context(ORIGIN):
        qs = getattr(Doc.objects.with_actor(DECIDED), entry)(reason="probe")
        assert not bypass_rows("probe").exists()  # Construction is lazy.
        if operation == "read":
            assert qs.count() == 2
            assert len(list(qs.all())) == 2
        elif operation == "async-read":

            async def read():
                assert await qs.acount() == 2
                assert len([row async for row in qs.all()]) == 2

            async_to_sync(read)()
        elif operation == "update":
            assert qs.update(label="changed") == 2
            assert list(qs.values_list("label", flat=True)) == ["changed", "changed"]
        else:
            qs.delete()
            assert qs.count() == 0
        assert_rows(enabled)
        assert not is_sudo() and current_actor() == ORIGIN


@pytest.mark.contract("AUDIT.bypass-setting", "AUDIT.instance-bypass", "AUDIT.with-actor-actors")
@pytest.mark.parametrize("enabled", [False, True])
def test_instance_entry_checks_and_writes_share_actor_and_row(enabled):
    with world(), override_settings(REBAC_AUDIT_BYPASSES=enabled), actor_context(ORIGIN):
        instance = Doc._base_manager.get(pk=1).with_actor(DECIDED).sudo(reason="probe")
        assert not bypass_rows("probe").exists()
        assert instance.check_access("read").allowed
        instance.label = "changed"
        instance.save(update_fields=["label"])
        instance.delete()
        assert_rows(enabled, actor=DECIDED)
        assert not is_sudo()


@pytest.mark.contract("AUDIT.bypass-setting", "AUDIT.embedded-bypass", "AUDIT.scoped-in-block")
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("shape", ["exists", "subquery", "in", "captured", "captured-embedded"])
def test_embedded_and_captured_bypasses(enabled, shape):
    with world(), override_settings(REBAC_AUDIT_BYPASSES=enabled), actor_context(ORIGIN):
        captured = shape.startswith("captured")
        if captured:
            with sudo(reason="probe"):
                inner = Doc.objects.scoped()
            assert_rows(enabled)
        else:
            inner = Doc.objects.sudo(reason="probe")
        if shape == "captured":
            assert inner.count() == 2
        elif shape in {"exists", "captured-embedded"}:
            query = Doc._base_manager.annotate(visible=Exists(inner.filter(pk=OuterRef("pk"))))
            assert list(query.values_list("visible", flat=True)) == [True, True]
        elif shape == "subquery":
            query = Doc._base_manager.annotate(
                visible=Subquery(inner.filter(pk=OuterRef("pk")).values("pk")[:1])
            )
            assert set(query.values_list("visible", flat=True)) == {1, 2}
        else:
            assert Doc._base_manager.filter(pk__in=inner.values("pk")).count() == 2
        assert_rows(enabled, count=2 if captured else 1)


@pytest.mark.contract("AUDIT.bypass-setting", "AUDIT.unowned-query-at-render")
@pytest.mark.parametrize("enabled", [False, True])
def test_bypass_resolved_only_at_compilation(enabled):
    with security_world(ZED):
        ids = list(ContentType.objects.order_by("pk").values_list("pk", flat=True)[:2])
        with system_context(reason="fixture"):
            for pk, label in zip(ids, ["z", "a"], strict=True):
                Doc.objects.create(pk=pk, label=label)
        with override_settings(REBAC_AUDIT_BYPASSES=enabled), actor_context(ORIGIN):
            inner = Doc.objects.sudo(reason="probe").filter(pk=OuterRef("pk")).values("label")[:1]
            query = ContentType.objects.filter(pk__in=ids).order_by(Subquery(inner))
            assert list(query.values_list("pk", flat=True)) == ids[::-1]
            assert_rows(enabled)


@pytest.mark.contract(
    "AUDIT.bypass-setting", "AUDIT.queryset-bypass-entry", "AUDIT.instance-bypass"
)
@pytest.mark.parametrize("instance", [False, True])
def test_switch_is_read_at_use_and_disabled_use_does_not_consume_entry(instance):
    with world(), actor_context(ORIGIN), evaluator_scope():
        target = Doc(pk=1) if instance else Doc.objects.all()
        target = target.sudo(reason="probe")

        def use():
            if instance:
                assert target.check_access("read").allowed
            else:
                assert target.all().count() == 2

        with override_settings(REBAC_AUDIT_BYPASSES=False):
            use()
            assert_rows(False)
        with override_settings(REBAC_AUDIT_BYPASSES=True):
            use()
            use()
            assert_rows(True)
        with override_settings(REBAC_AUDIT_BYPASSES=False):
            use()
            assert_rows(True)  # Existing row is untouched.
        with override_settings(REBAC_AUDIT_BYPASSES=True), evaluator_scope():
            use()
            assert_rows(True, count=2)


@pytest.mark.contract(
    "AUDIT.bypass-setting", "AUDIT.rollback-rewrites", "AUDIT.follows-transaction"
)
@pytest.mark.parametrize("enabled", [False, True])
def test_bypass_row_is_retried_after_rollback(enabled):
    with world(), override_settings(REBAC_AUDIT_BYPASSES=enabled), actor_context(ORIGIN):
        qs = Doc.objects.sudo(reason="probe")
        with transaction.atomic():
            assert qs.count() == 2
            assert_rows(enabled)
            transaction.set_rollback(True)
        assert_rows(False)
        assert qs.count() == 2
        assert_rows(enabled)


@pytest.mark.contract(
    "AUDIT.confirmation", "AUDIT.rollback-rewrites", "AUDIT.queryset-bypass-entry"
)
def test_commit_callback_identifies_only_bypass_confirmations():
    with world(), override_settings(REBAC_AUDIT_BYPASSES=True), actor_context(ORIGIN):
        rows = Doc.objects.sudo(reason="probe")
        committed = []
        with transaction.atomic():
            transaction.on_commit(lambda: committed.append(True))
            with transaction.atomic():
                assert rows.count() == 2
                assert isinstance(connection.run_on_commit[-1][1], AuditConfirmation)
                transaction.set_rollback(True)
            assert not bypass_rows("probe").exists()
            assert not any(
                isinstance(hook, AuditConfirmation) for _, hook, _ in connection.run_on_commit
            )
            assert rows.count() == 2
            confirmations = [
                hook
                for _, hook, _ in connection.run_on_commit
                if isinstance(hook, AuditConfirmation)
            ]
            assert len(confirmations) == 1 and callable(confirmations[0])
            assert rows.filter(pk=1).exists()
            assert_rows(True)
        assert committed == [True]
        assert rows.count() == 2
        assert_rows(True)


@pytest.mark.contract("AUDIT.bypass-setting", "AUDIT.bypass-no-statements")
def test_default_off_and_statement_counts(record_property):
    assert app_settings.REBAC_AUDIT_BYPASSES is False
    with world(), actor_context(ORIGIN):
        with CaptureQueriesContext(connection) as default_block:
            with sudo(reason="default-block"):
                assert is_sudo()
        with CaptureQueriesContext(connection) as default_query:
            assert Doc.objects.sudo(reason="default-query").count() == 2
        counts = {"default": {"block": len(default_block), "queryset": len(default_query)}}
        for enabled in [True, False]:
            with override_settings(REBAC_AUDIT_BYPASSES=enabled):
                with CaptureQueriesContext(connection) as block:
                    with sudo(reason="cost-block"):
                        assert is_sudo()
                with CaptureQueriesContext(connection) as query:
                    assert Doc.objects.sudo(reason="cost-query").count() == 2
                counts[str(enabled)] = {"block": len(block), "queryset": len(query)}
        record_property("spec.bypass_statements", counts)
        assert counts == {
            "default": {"block": 0, "queryset": 1},
            "True": {"block": 1, "queryset": 2},
            "False": {"block": 0, "queryset": 1},
        }
        assert bypass_rows("cost-block").count() == 1
        assert bypass_rows("cost-query").count() == 1


@pytest.mark.contract("AUDIT.bypass-setting-type")
@pytest.mark.parametrize("malformed", ["False", 0, None])
def test_malformed_setting_reads_on_and_reports_e028(malformed):
    with override_settings(REBAC_AUDIT_BYPASSES=malformed), actor_context(ORIGIN):
        issues = run_checks(tags=["rebac"], databases=["default"])
        assert any(i.id == "rebac.E028" and "REBAC_AUDIT_BYPASSES" in i.msg for i in issues)
        with sudo(reason="probe"):
            assert is_sudo()
        assert_rows(True)


@pytest.mark.contract("SURF.sudo-reason", "AUDIT.block-bypass")
@pytest.mark.parametrize("entry", ["sudo", "system_context"])
def test_pinned_and_ambient_reasons_are_independent(entry):
    with override_settings(REBAC_AUDIT_BYPASSES=True):
        rows = getattr(Doc.objects, entry)(reason="queryset")
        instance = Doc(pk=1).sudo(reason="instance")
        assert current_sudo_reason() is None
        assert rows.sudo_reason() == "queryset" and instance.sudo_reason() == "instance"
        with system_context(reason="outer"):
            assert current_sudo_reason() == "outer"
            with sudo(reason="inner"):
                assert current_sudo_reason() == "inner"
                assert rows.filter(pk=1).sudo_reason() == "queryset"
                assert instance.sudo_reason() == "instance"
                assert Doc.objects.all().sudo_reason() is None
                assert Doc().sudo_reason() is None
                assert rows.with_actor(DECIDED).sudo_reason() is None
                assert pickle.loads(pickle.dumps(rows)).sudo_reason() is None
                assert pickle.loads(pickle.dumps(instance)).sudo_reason() is None
            assert current_sudo_reason() == "outer"
        assert current_sudo_reason() is None
        assert rows.sudo_reason() == "queryset" and instance.sudo_reason() == "instance"
        assert instance.unsudo().sudo_reason() is None
        assert list(bypass_rows().order_by("pk").values_list("reason", flat=True)) == [
            "outer",
            "inner",
        ]


@pytest.mark.contract("AUDIT.bypass-setting", "ENF.allow-sudo-false", "ENF.sudo-reason-required")
@pytest.mark.parametrize("enabled", [False, True])
def test_reason_and_allow_sudo_gates_are_independent(enabled):
    with override_settings(REBAC_AUDIT_BYPASSES=enabled), actor_context(ORIGIN):
        with pytest.raises(RebacError, match="requires reason"):
            with sudo():
                pytest.fail("missing reason admitted")
        for target in [Doc.objects, Doc(pk=1)]:
            with pytest.raises(RebacError, match="requires reason"):
                target.sudo(reason="")
        with override_settings(REBAC_ALLOW_SUDO=False):
            with pytest.raises(RebacError, match="REBAC_ALLOW_SUDO"):
                with sudo(reason="refused"):
                    pytest.fail("sudo admitted")
            for target in [Doc.objects, Doc(pk=1)]:
                with pytest.raises(RebacError, match="REBAC_ALLOW_SUDO"):
                    target.sudo(reason="refused")
            with system_context(reason="probe"):
                assert is_sudo()
        assert_rows(enabled)
        with override_settings(REBAC_REQUIRE_SUDO_REASON=False):
            with sudo():
                assert is_sudo()
        assert_rows(enabled, reason="")
        assert not bypass_rows("refused").exists()


@pytest.mark.contract("AUDIT.bypass-setting", "AUDIT.superuser-request")
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("drf", [False, True])
def test_superuser_elevation_is_independent_of_audit(enabled, drf):
    class SessionAPI(PlainAPI):
        authentication_classes = (SessionAuthentication,)

    def ordinary(request):
        return JsonResponse({"actor": str(current_actor()), "rows": list(Doc.objects.values("id"))})

    with security_world(HTTP_ZED):
        user, _, _ = identities()
        client = APIClient()
        callback = SessionAPI.as_view() if drf else ordinary
        with routed(callback, REBAC_AUDIT_BYPASSES=enabled):
            client.force_login(user)
            response = client.get("/probe/")
        assert response.status_code == 200
        assert {row["id"] for row in response.json()["rows"]} == {1, 2}
        rows = list(bypass_rows("superuser-bypass"))
        assert len(rows) == int(enabled)
        assert all(actors(row) == (to_subject_ref(user), to_subject_ref(user)) for row in rows)


@pytest.mark.contract(
    "AUDIT.bypass-setting", "AUDIT.tier3-mutation", "AUDIT.denial-row", "AUDIT.denials-off"
)
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("denials", [False, True])
def test_grants_revokes_and_denials_keep_their_rules(enabled, denials):
    with world(), override_settings(REBAC_AUDIT_BYPASSES=enabled, REBAC_AUDIT_DENIALS=denials):
        tuple_ = RelationshipTuple(ObjectRef("spec/doc", "1"), "owner", DECIDED)
        with actor_context(ORIGIN):
            write_relationships([tuple_])
            delete_relationship(tuple_)
            instance = Doc._base_manager.get(pk=1).with_actor(ORIGIN)
            instance.label = "denied"
            with pytest.raises(PermissionDenied):
                instance.save(update_fields=["label"])
        assert (
            PermissionAuditEvent.objects.filter(kind="rel.grant", target_repr=str(tuple_)).count()
            == 1
        )
        assert (
            PermissionAuditEvent.objects.filter(kind="rel.revoke", target_repr=str(tuple_)).count()
            == 1
        )
        assert PermissionAuditEvent.objects.filter(reason__startswith="denied:").count() == int(
            denials
        )
        assert not bypass_rows().exists()
