"""A history reader can snapshot stored values without gaining a writer."""

import pickle

import pytest
from django.db import transaction
from django.test import override_settings

from rebac import (
    MissingActorError,
    ObjectRef,
    PermissionDenied,
    RebacError,
    RelationshipTuple,
    SubjectRef,
    actor_context,
    by_key,
    current_actor,
    evaluator_scope,
    statement_keys,
    system_context,
    write_relationships,
)
from rebac.field_visibility import redacted_fields
from spec.app.models import Doc
from spec.databases import route_to
from spec.security import security_world
from spec.test_bypass_audit import bypass_rows
from spec.test_security_audit import actors

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.contract("SURF.scoped-for-write"),
]
READER = SubjectRef.of("spec/person", "1")
EDITOR = SubjectRef.of("spec/person", "2")
ZED = """
definition spec/person {}
definition spec/doc {
    relation viewer: spec/person
    relation editor: spec/person
    permission read = (viewer + editor)
    permission read__label = editor
    permission write = editor
    permission delete = editor
}
"""


@pytest.fixture
def documents():
    with security_world(ZED):
        with system_context(reason="seed stored documents"):
            Doc.objects.bulk_create(Doc(pk=pk, label=f"stored {pk}") for pk in (1, 2, 3))
        write_relationships(
            [
                RelationshipTuple(ObjectRef("spec/doc", "1"), "viewer", READER),
                RelationshipTuple(ObjectRef("spec/doc", "1"), "editor", EDITOR),
                RelationshipTuple(ObjectRef("spec/doc", "2"), "viewer", EDITOR),
                RelationshipTuple(ObjectRef("spec/doc", "3"), "viewer", READER),
            ]
        )
        yield Doc.objects.with_actor(READER).on_field_deny("redact").filter(pk__lt=3).order_by("pk")


@pytest.mark.contract("AUDIT.queryset-bypass-entry", "AUDIT.bypass-setting", "SURF.public-helpers")
@pytest.mark.parametrize("audit,bypasses", [(True, True), (True, False), (False, True)])
def test_stored_snapshots_preserve_guarded_keys_and_share_audit(documents, audit, bypasses):
    with (
        override_settings(
            REBAC_ALLOW_SUDO=False, REBAC_AUDIT_ENABLED=audit, REBAC_AUDIT_BYPASSES=bypasses
        ),
        actor_context(READER),
        transaction.atomic(),
    ):
        (visible,) = documents.all()
        assert visible.pk == 1 and redacted_fields(visible) == {"label"}
        assert visible.label is None
        scope = documents.scoped_for_write(reason="history")
        assert scope.sudo_reason() == "history"
        assert not bypass_rows("history").exists()
        with evaluator_scope():
            locked = scope.select_for_update()
            keys = statement_keys(locked)
            assert keys == [1]
            snapshots = [row for _, batch in by_key(locked, keys) for row in batch]
            assert [(row.pk, row.label) for row in snapshots] == [(1, "stored 1")]
            assert not redacted_fields(snapshots[0])
            assert snapshots[0].sudo_reason() is None
            assert list(locked.filter(pk__lte=2).values("pk", "label")) == [
                {"pk": 1, "label": "stored 1"}
            ]
            assert not scope.filter(pk=2).exists()
            assert bypass_rows("history").count() == int(audit and bypasses)
        with evaluator_scope(), actor_context(EDITOR):
            assert statement_keys(scope) == [1]
            assert scope.get().label == "stored 1"
        events = list(bypass_rows("history").order_by("pk"))
        expected = [(READER, READER), (READER, EDITOR)]
        assert [actors(row) for row in events] == (expected if audit and bypasses else [])
        assert statement_keys(documents) == keys


@pytest.mark.contract("AUDIT.queryset-bypass-entry", "AUDIT.embedded-bypass")
@pytest.mark.parametrize("embedded", [False, True])
def test_pinned_writer_without_an_ambient_actor(documents, embedded):
    assert current_actor() is None
    with override_settings(REBAC_AUDIT_BYPASSES=True):
        scoped = documents.scoped_for_write(reason="pinned")
        if embedded:
            assert Doc._base_manager.filter(pk__in=scoped.values("pk")).get().pk == 1
        else:
            assert scoped.get().label == "stored 1"
        event = bypass_rows("pinned").get()
        assert actors(event) == (READER, SubjectRef.of("", ""))


def test_eager_writer_survives_clones_and_scope_rebuilds(documents):
    with actor_context(READER):
        scoped = Doc.objects.filter(pk__lt=3).scoped_for_write(reason="history")
    with actor_context(EDITOR), transaction.atomic():
        rows = scoped.filter(pk__in=[1, 2]).select_for_update().values("label")
        assert list(rows) == [{"label": "stored 1"}]
        assert statement_keys(scoped.scoped_for_write(reason="second")) == [1]
        assert statement_keys(scoped.with_action("write")) == []
        assert statement_keys(scoped | scoped.filter(pk=2)) == [1]
        assert statement_keys(documents.with_actor(EDITOR)) == [1, 2]
        writer = documents.with_actor(EDITOR).with_action("write")
        assert statement_keys(writer.scoped_for_write(reason="update")) == [1]
        assert writer.update(label="changed") == 1
        assert Doc._base_manager.get(pk=2).label == "stored 2"


@pytest.mark.parametrize("strict", [True, False])
def test_missing_authority_fails_closed(documents, strict):
    with override_settings(REBAC_STRICT_MODE=strict, REBAC_AUDIT_BYPASSES=True):
        with pytest.raises(MissingActorError):
            Doc.objects.scoped_for_write(reason="history")
        assert not bypass_rows("history").exists()


@pytest.mark.parametrize("entry", ["sudo", "system_context"])
def test_explicit_bypass_preserves_filters_and_has_its_own_reason(documents, entry):
    with override_settings(REBAC_AUDIT_BYPASSES=True):
        writer = getattr(documents, entry)(reason="original")
        snapshot = writer.scoped_for_write(reason="history")
        assert statement_keys(snapshot) == [1, 2]
        assert writer.sudo_reason() == "original"
        assert snapshot.sudo_reason() == "history"
        assert bypass_rows("history").count() == 1
        assert not bypass_rows("original").exists()
        with pytest.raises(TypeError, match="read-only"):
            snapshot.update(label="forbidden")
        assert writer.count() == 2
        assert bypass_rows("original").count() == 1


def test_pinned_actor_outranks_ambient_bypass(documents):
    with system_context(reason="outer"):
        scoped = documents.scoped_for_write(reason="actor")
        unscoped = Doc.objects.filter(pk__lt=3).scoped_for_write(reason="system")
    assert statement_keys(scoped) == [1]
    assert statement_keys(unscoped) == [1, 2]


@pytest.mark.second_database
@pytest.mark.django_db(transaction=True, databases=["default", "second"])
def test_write_scope_locks_on_the_requested_database():
    with security_world(ZED, using="second"):
        with system_context(reason="seed second store"):
            Doc.objects.using("second").create(pk=1, label="second")
        write_relationships([RelationshipTuple(ObjectRef("spec/doc", "1"), "viewer", READER)])
        with route_to("default"), transaction.atomic(using="second"):
            rows = Doc.objects.using("second").with_actor(READER).scoped_for_write(reason="history")
            assert rows.select_for_update().get(pk=1).label == "second"


@pytest.mark.parametrize(
    "operation",
    [
        lambda rows: rows.update(label="changed"),
        lambda rows: rows.delete(),
        lambda rows: rows.create(pk=4),
        lambda rows: rows.insert(Doc(pk=4)),
        lambda rows: rows.get_or_create(pk=4),
        lambda rows: rows.update_or_create(pk=1, defaults={"label": "changed"}),
        lambda rows: rows.bulk_create([Doc(pk=4)]),
        lambda rows: rows.bulk_update([Doc(pk=1, label="changed")], ["label"]),
        lambda rows: rows.raw(""),
    ],
    ids=[
        "update",
        "delete",
        "create",
        "insert",
        "get-or-create",
        "update-or-create",
        "bulk-create",
        "bulk-update",
        "raw",
    ],
)
def test_write_scope_is_read_only_even_on_clones(documents, operation):
    rows = documents.scoped_for_write(reason="history").filter(pk=1)
    with pytest.raises(TypeError, match="read-only"):
        operation(rows)
    assert list(Doc._base_manager.order_by("pk").values_list("label", flat=True)) == [
        "stored 1",
        "stored 2",
        "stored 3",
    ]


@pytest.mark.contract("AUDIT.queryset-bypass-entry")
def test_write_authority_is_separate_and_engine_captures_stay_private(documents):
    with override_settings(REBAC_AUDIT_BYPASSES=True), actor_context(READER):
        snapshot = documents.scoped_for_write(reason="history")
        stored = snapshot.get(pk=1)
        stored.label = "denied"
        with pytest.raises(PermissionDenied):
            stored.save(update_fields=["label"])
        with pytest.raises(PermissionDenied):
            documents.update(label="denied")
        rebound = snapshot.with_actor(EDITOR).filter(pk=1)
        assert rebound.sudo_reason() is None
        assert rebound.update(label="allowed") == 1
        assert Doc._base_manager.get(pk=1).label == "allowed"
        assert list(bypass_rows().values_list("reason", flat=True)) == ["history"]


@pytest.mark.contract("ENF.sudo-reason-required")
@pytest.mark.parametrize("required", [True, False])
def test_write_scope_always_requires_a_reason(required):
    with override_settings(REBAC_REQUIRE_SUDO_REASON=required):
        with pytest.raises(TypeError):
            Doc.objects.scoped_for_write()
        for reason in (None, "", "  "):
            with pytest.raises(RebacError, match="reason"):
                Doc.objects.scoped_for_write(reason=reason)


def test_pickle_drops_the_write_scope_and_its_results(documents):
    snapshot = documents.scoped_for_write(reason="history")
    assert [row.pk for row in snapshot] == [1]
    restored = pickle.loads(pickle.dumps(snapshot))
    assert restored.sudo_reason() is None and not restored.is_sudo()
    with pytest.raises(MissingActorError):
        list(restored)
    with actor_context(READER):
        (visible,) = restored.all()
        assert visible.pk == 1 and redacted_fields(visible) == {"label"}


@pytest.mark.contract("ENF.disabled-querysets")
def test_write_scope_stays_read_only_without_enforcement(documents):
    with override_settings(REBAC_ENABLED=False):
        snapshot = documents.scoped_for_write(reason="history")
        assert [row.pk for row in snapshot] == [1, 2]
        with pytest.raises(TypeError, match="read-only"):
            snapshot.delete()
