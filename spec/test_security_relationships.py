"""TOUCH/delete agree with SpiceDB; malformed model identities are refused."""

from dataclasses import replace
from datetime import UTC, datetime

import grpc
import pytest
from authzed.api import v1
from django.test import override_settings
from google.protobuf.struct_pb2 import Struct
from google.protobuf.timestamp_pb2 import Timestamp
from hypothesis import given
from hypothesis import strategies as st

from rebac import (
    ObjectRef,
    RelationshipTuple,
    SubjectRef,
    backend,
    delete_relationship,
    system_context,
    write_relationships,
)
from rebac.models import active_relationship_model
from spec.app.models import Doc
from spec.security import security_world
from spec.surfaces.library import observation_scope
from spec.surfaces.spicedb import SpiceDB, object_ref

ZED = """
use expiration
caveat first(flag bool) { flag }
caveat second(flag bool) { !flag }
definition spec/person {}
definition spec/item {
    relation viewer: spec/person with first | spec/person with second | spec/person | spec/person with expiration
    permission read = viewer
}
"""


@pytest.fixture
def cel_runtime():
    # cel-python's public environment constructor sets its recursion limit.
    # Initialize it before Hypothesis owns and checks that process setting.
    from celpy import Environment

    Environment()


def oracle_tuple(caveat, flag, expires):
    row = v1.Relationship(
        resource=object_ref("spec/item", "1"),
        relation="viewer",
        subject=v1.SubjectReference(object=object_ref("spec/person", "1")),
    )
    if caveat:
        context = Struct()
        context.update({"flag": flag})
        row.optional_caveat.CopyFrom(v1.ContextualizedCaveat(caveat_name=caveat, context=context))
    if expires:
        value = Timestamp()
        value.FromDatetime(expires)
        row.optional_expires_at.CopyFrom(value)
    return row


def oracle_write(oracle, row, operation):
    oracle.permissions.WriteRelationships(
        v1.WriteRelationshipsRequest(
            updates=[v1.RelationshipUpdate(operation=operation, relationship=row)]
        ),
        **oracle.rpc,
    )


def oracle_allowed(oracle):
    result = oracle.permissions.CheckPermission(
        v1.CheckPermissionRequest(
            consistency=v1.Consistency(fully_consistent=True),
            resource=object_ref("spec/item", "1"),
            permission="read",
            subject=v1.SubjectReference(object=object_ref("spec/person", "1")),
        ),
        **oracle.rpc,
    )
    return result.permissionship == v1.CheckPermissionResponse.PERMISSIONSHIP_HAS_PERMISSION


@pytest.mark.django_db(transaction=True)
@pytest.mark.spicedb
@pytest.mark.slow
@pytest.mark.contract(
    "WRITE.duplicate-write", "WRITE.delete-exact", "WRITE.caveated-any-write-path"
)
@given(
    st.lists(
        st.tuples(st.sampled_from(["", "first", "second"]), st.booleans(), st.booleans()),
        min_size=2,
        max_size=5,
    )
)
def test_touch_and_delete_identity(oracle_channel, cel_runtime, changes):
    oracle = SpiceDB(oracle_channel)
    oracle.schema.WriteSchema(v1.WriteSchemaRequest(schema=ZED), **oracle.rpc)
    actor = SubjectRef.of("spec/person", "1")
    target = ObjectRef("spec/item", "1")
    with security_world(ZED):
        for caveat, flag, expiring in changes:
            expires = datetime(2099, 1, 1, tzinfo=UTC) if expiring and not caveat else None
            tup = RelationshipTuple(
                target,
                "viewer",
                actor,
                caveat_name=caveat,
                caveat_context={"flag": flag} if caveat else {},
                expires_at=expires,
            )
            write_relationships([tup])
            oracle_write(
                oracle, oracle_tuple(caveat, flag, expires), v1.RelationshipUpdate.OPERATION_TOUCH
            )
            row = active_relationship_model().objects.get()
            assert row.caveat_name == caveat
            assert row.caveat_context == (tup.caveat_context or None)
            assert row.expires_at == expires
            with observation_scope():
                assert backend().has_access(
                    subject=actor, action="read", resource=target
                ) == oracle_allowed(oracle)
        # Delete by identity with deliberately different caveat metadata.
        delete_relationship(RelationshipTuple(target, "viewer", actor))
        oracle_write(oracle, oracle_tuple("", False, None), v1.RelationshipUpdate.OPERATION_DELETE)
        assert active_relationship_model().objects.count() == 0
        assert not oracle_allowed(oracle)


@pytest.mark.django_db(transaction=True)
@pytest.mark.spicedb
@pytest.mark.contract("WRITE.duplicate-write", "WRITE.write-atomic")
def test_batch_rejects_repeated_identity(oracle_channel):
    oracle = SpiceDB(oracle_channel)
    oracle.schema.WriteSchema(v1.WriteSchemaRequest(schema=ZED), **oracle.rpc)
    with security_world(ZED):
        tup = RelationshipTuple(
            ObjectRef("spec/item", "1"), "viewer", SubjectRef.of("spec/person", "1")
        )
        with pytest.raises(ValueError, match="Duplicate relationship identity"):
            write_relationships(
                [tup, replace(tup, caveat_name="first", caveat_context={"flag": True})]
            )
        assert not active_relationship_model().objects.exists()
        with pytest.raises(grpc.RpcError) as exc:
            oracle.permissions.WriteRelationships(
                v1.WriteRelationshipsRequest(
                    updates=[
                        v1.RelationshipUpdate(
                            operation=v1.RelationshipUpdate.OPERATION_TOUCH,
                            relationship=oracle_tuple(name, True, None),
                        )
                        for name in ("", "first")
                    ]
                ),
                **oracle.rpc,
            )
        assert exc.value.code() == grpc.StatusCode.INVALID_ARGUMENT


MODEL_ZED = """
definition spec/person {}
definition spec/doc {
    relation viewer: spec/person
    permission read = viewer
}
"""


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("IDENT.non-canonical-wire-id", "WRITE.write-validated")
@given(st.sampled_from(["01", "+1", " 1", "1 ", "1.0", "1x", "x"]))
def test_noncanonical_model_ids_refused_under_both_settings(wire):
    with security_world(MODEL_ZED):
        for trusted in (False, True):
            with override_settings(REBAC_TRUSTED_IDS=trusted):
                with pytest.raises(ValueError, match="Non-canonical"):
                    write_relationships(
                        [
                            RelationshipTuple(
                                ObjectRef("spec/doc", wire),
                                "viewer",
                                SubjectRef.of("spec/person", "1"),
                            )
                        ]
                    )
        assert not active_relationship_model().objects.exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("CFG.trusted-ids-not-invariant")
@pytest.mark.parametrize("trusted", [False, True])
def test_trusted_numeric_out_of_band_identity(trusted):
    with security_world(MODEL_ZED), override_settings(REBAC_TRUSTED_IDS=trusted):
        with system_context(reason="security fixture"):
            Doc.objects.create(pk=1)
        # Documented low-level manager, deliberately outside validated API writes.
        active_relationship_model().objects.create(
            resource_type="spec/doc",
            resource_id="01",
            relation="viewer",
            subject_type="spec/person",
            subject_id="1",
        )
        with observation_scope():
            found = list(
                Doc.objects.with_actor(SubjectRef.of("spec/person", "1")).values_list(
                    "pk", flat=True
                )
            )
            # Malformed storage has no answer-neutral guarantee under trusted IDs:
            # an exact-wire path denies, a cast path can admit the canonical row.
            if trusted:
                assert found in ([], [1])
            else:
                assert found == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.slow
@pytest.mark.contract("WRITE.duplicate-write", "WRITE.caveated-any-write-path")
def test_relationship_identity_migration_keeps_highest_write_and_reports(caplog):
    """Upgrade old duplicate identities in both physical relationship tables."""
    import logging

    from django.core.management import call_command
    from django.db import IntegrityError, connection, transaction

    from rebac._storage import copying_storage
    from rebac.models import Relationship, RelationshipRegistry

    caplog.set_level(logging.DEBUG, logger="rebac.migrations.0011_relationship_identity")
    old_constraints = []

    class ObserveCollapse(logging.Handler):
        def emit(self, record):
            if record.getMessage().startswith("Collapsed"):
                name = record.args[0]
                model = Relationship if name == "Relationship" else RelationshipRegistry
                with connection.cursor() as cursor:
                    constraints = connection.introspection.get_constraints(
                        cursor, model._meta.db_table
                    )
                old_constraints.append(
                    any(c["unique"] and "caveat_name" in c["columns"] for c in constraints.values())
                )

    handler = ObserveCollapse()
    logging.getLogger().addHandler(handler)
    try:
        call_command("migrate", "rebac", "0010", verbosity=0)
        survivors = {}
        # The old state has rows in both physical tables, which E031 refuses
        # to an ordinary first write. Stage it as a storage copy does, so the
        # outcome doesn't depend on whether this process already checked.
        staging = copying_storage.set(True)
        try:
            for model in (Relationship, RelationshipRegistry):
                for name, xid in (("old", 1), ("new", 7), ("tie", 7)):
                    row = model.objects.create(
                        resource_type="spec/item",
                        resource_id="1",
                        relation="viewer",
                        subject_type="spec/person",
                        subject_id="1",
                        caveat_name=name,
                        caveat_context=(
                            {"flag": True}
                            if name == "tie"
                            else {"flag": False, "secret": "do-not-log"}
                        ),
                        written_at_xid=xid,
                    )
                    survivors[model] = row.pk
        finally:
            copying_storage.reset(staging)
        call_command("migrate", "rebac", "0012", verbosity=0)
        for model in (Relationship, RelationshipRegistry):
            kept = model.objects.get()
            assert kept.pk == survivors[model]
            assert kept.caveat_name == "tie"
            assert kept.caveat_context == {"flag": True}
            assert f"Collapsed {model.__name__} identity" in caplog.text
            deleted = [
                row
                for record in caplog.records
                if record.getMessage().startswith(f"Removed {model.__name__} duplicate records")
                for row in record.args[-1]
            ]
            assert all(isinstance(row, dict) for row in deleted)
            assert {row["caveat_name"] for row in deleted} == {"old", "new"}
            assert all(
                row["caveat_context"] == {"flag": False, "secret": "do-not-log"} for row in deleted
            )
            warnings = [
                record.getMessage()
                for record in caplog.records
                if record.levelno >= logging.WARNING
            ]
            assert warnings
            assert all(
                "do-not-log" not in message and "caveat_context" not in message
                for message in warnings
            )
            assert all("expires_at" in row and "written_at_xid" in row for row in deleted)
            assert all(
                row["resource_type"] == "spec/item"
                and row["resource_id"] == "1"
                and row["subject_type"] == "spec/person"
                and row["subject_id"] == "1"
                for row in deleted
            )
            with transaction.atomic(), pytest.raises(IntegrityError):
                model.objects.create(
                    resource_type="spec/item",
                    resource_id="1",
                    relation="viewer",
                    subject_type="spec/person",
                    subject_id="1",
                    caveat_name="different",
                )
        assert old_constraints and all(old_constraints)
    finally:
        logging.getLogger().removeHandler(handler)
        # The assertions target 0012, but the next test must see the current
        # schema, including migrations added after this upgrade regression.
        call_command("migrate", "rebac", verbosity=0)


@pytest.mark.django_db(transaction=True)
@pytest.mark.spicedb
@pytest.mark.contract("SCHEMA.spicedb-accepts-same", "WRITE.expiration-on-write")
def test_expiring_subject_alternative_acceptance(oracle_channel):
    """Keep the additional parser finding encountered by the TOUCH cases visible."""
    zed = """
use expiration
definition spec/person {}
definition spec/item {
    relation viewer: spec/person with expiration | spec/person
    permission read = viewer
}
"""
    oracle = SpiceDB(oracle_channel)
    oracle.schema.WriteSchema(v1.WriteSchemaRequest(schema=zed), **oracle.rpc)
    with security_world(zed):
        pass


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("IDENT.non-canonical-wire-id", "WRITE.write-validated")
@given(st.sampled_from(["01", "+1", " 1", "1.0", "1x"]))
def test_noncanonical_model_subject_ids_are_refused(wire):
    zed = """
definition auth/user {}
definition spec/folder { relation owner: auth/user }
definition spec/doc {
    relation link: spec/folder
    relation viewer: auth/user | auth/user:*
    permission read = viewer
}
"""
    with security_world(zed), override_settings(REBAC_TRUSTED_IDS=True):
        for type_, relation in (("spec/folder", "link"), ("auth/user", "viewer")):
            with pytest.raises(ValueError, match="Non-canonical subject"):
                write_relationships(
                    [
                        RelationshipTuple(
                            ObjectRef("spec/doc", "1"), relation, SubjectRef.of(type_, wire)
                        )
                    ]
                )
        write_relationships(
            [
                RelationshipTuple(
                    ObjectRef("spec/doc", "1"), "viewer", SubjectRef.of("auth/user", "*")
                )
            ]
        )
        assert active_relationship_model().objects.count() == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("SCHEMA.unset-ids-command", "IDENT.non-canonical-wire-id")
def test_id_scan_reports_stored_noncanonical_resources_and_subjects():
    from io import StringIO

    from django.core.management import CommandError, call_command

    model = active_relationship_model()
    for resource_id, subject_type, subject_id in (
        ("01", "auth/user", "1"),
        ("1", "spec/folder", "01"),
        ("2", "auth/user", "*"),
        ("3", "unmapped/person", "01"),
    ):
        model.objects.create(
            resource_type="spec/doc",
            resource_id=resource_id,
            relation="viewer",
            subject_type=subject_type,
            subject_id=subject_id,
        )
    output, errors = StringIO(), StringIO()
    with pytest.raises(CommandError) as exc:
        call_command(
            "rebac", "unset-ids", "--noncanonical", "--check", stdout=output, stderr=errors
        )
    assert exc.value.returncode == 1
    assert "resource id is non-canonical: '01'" in output.getvalue()
    assert "subject id is non-canonical: '01'" in output.getvalue()
    assert len(output.getvalue().splitlines()) == 2
    assert model.objects.count() == 4


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("WRITE.memberships", "WRITE.roles", "SCHEMA.revoke-command")
def test_caveated_revoke_counts_and_strict_command():
    from io import StringIO

    from django.core.management import call_command

    from rebac import memberships, roles

    zed = """
caveat allowed(ok bool) { ok }
definition spec/person {}
definition spec/container { relation member: spec/person with allowed | spec/person }
definition spec/role {
    relation member: spec/person with allowed | spec/person
    relation includes: spec/role with allowed | spec/role
}
"""
    actor = SubjectRef.of("spec/person", "1")
    with security_world(zed):
        for container in ("spec/container:1", "spec/role:one"):
            memberships.grant(subject=actor, container=container, caveat_name="allowed")
            assert memberships.revoke(subject=actor, container=container) == 1
            assert memberships.revoke(subject=actor, container=container) == 0
            memberships.grant(subject=actor, container=container, caveat_name="allowed")
            output = StringIO()
            call_command("rebac", "revoke", container, str(actor), "--strict", stdout=output)
            assert output.getvalue().strip() == "1"
        write_relationships(
            [
                RelationshipTuple(
                    ObjectRef("spec/role", "parent"),
                    "includes",
                    SubjectRef.of("spec/role", "child"),
                    caveat_name="allowed",
                )
            ]
        )
        assert roles.unimply(parent="spec/role:parent", child="spec/role:child") == 1
        assert not active_relationship_model().objects.exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("WRITE.memberships", "SCHEMA.revoke-command")
def test_revoke_metadata_arguments_warn_instead_of_silently_ignoring():
    from io import StringIO

    from django.core.management import call_command

    from rebac import memberships

    with security_world(
        "definition spec/person {} definition spec/container { relation member: spec/person }"
    ):
        actor = SubjectRef.of("spec/person", "1")
        memberships.grant(subject=actor, container="spec/container:1")
        with pytest.warns(DeprecationWarning, match="deprecated and ignored"):
            assert (
                memberships.revoke(
                    subject=actor, container="spec/container:1", caveat_name="ignored"
                )
                == 1
            )
        memberships.grant(subject=actor, container="spec/container:1")
        out, err = StringIO(), StringIO()
        call_command(
            "rebac",
            "revoke",
            "spec/container:1",
            str(actor),
            "--caveat",
            "ignored",
            "--strict",
            stdout=out,
            stderr=err,
        )
        assert out.getvalue().strip() == "1"
        assert "deprecated and ignored" in err.getvalue()


@pytest.mark.contract("IDENT.type-prefix", "IDENT.id-attr", "IDENT.rebac-subject")
def test_resource_and_subject_models_follow_registry_and_prefix(monkeypatch):
    from django.apps import apps
    from django.test.utils import isolate_apps

    from rebac import RebacMixin, resources
    from spec.app.models import Key

    with isolate_apps("spec.app") as registry:
        monkeypatch.setattr(apps, "get_models", registry.get_models)

        class Parent(RebacMixin):
            class Meta:
                app_label = "spec_app"
                rebac_resource_type = "spec/shared"

        class Child(Parent):
            class Meta:
                app_label = "spec_app"
                rebac_resource_type = "spec/shared"

        class Proxy(Parent):
            class Meta:
                app_label = "spec_app"
                proxy = True
                rebac_resource_type = "spec/shared"

        assert registry.get_models() == [Parent, Child, Proxy]
        # Django caches the list, so count visits to its first model, not
        # calls to get_models(). Misses and subject lookups share the scan.
        original = resources.model_resource_type
        scans = 0

        def observe(model):
            nonlocal scans
            if model is Parent:
                scans += 1
            return original(model)

        monkeypatch.setattr(resources, "model_resource_type", observe)
        assert resources.model_for_resource_type("spec/shared") is Parent
        assert resources.model_for_subject_type("spec/shared") == (Parent, "pk")
        assert resources.model_for_resource_type("spec/late") is None
        assert resources.model_for_subject_type("spec/late") is None
        assert scans == 1

        class Late(RebacMixin):
            class Meta:
                app_label = "spec_app"
                rebac_resource_type = "spec/late"

        assert resources.model_for_resource_type("spec/late") is Late
        assert resources.model_for_resource_type("spec/shared") is Parent
        assert scans == 2
        with override_settings(REBAC_TYPE_PREFIX="tenant/"):
            assert resources.model_for_resource_type("spec/late") is None
            assert resources.model_for_resource_type("tenant/spec/late") is Late
            assert resources.model_for_subject_type("tenant/spec/shared") == (Parent, "pk")
            assert resources.model_for_subject_type("tenant/spec/key") == (Key, "pk")
            assert scans == 3
        assert resources.model_for_resource_type("tenant/spec/shared") is None
        assert resources.model_for_resource_type("spec/shared") is Parent
        assert scans == 4


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("WRITE.write-validated")
def test_batch_model_discovery_is_bounded_by_distinct_types(monkeypatch):
    from django.apps import apps

    with security_world(MODEL_ZED):
        engine = backend()
        actor = SubjectRef.of("spec/person", "1")
        engine.has_access(subject=actor, action="read", resource=ObjectRef("spec/doc", "1"))
        original = apps.get_models
        calls = []

        def observe(*args, **kwargs):
            calls.append(None)
            return original(*args, **kwargs)

        monkeypatch.setattr(apps, "get_models", observe)
        engine.write_relationships([RelationshipTuple(ObjectRef("spec/doc", "1"), "viewer", actor)])
        single = len(calls)
        calls.clear()
        engine.write_relationships(
            [
                RelationshipTuple(ObjectRef("spec/doc", str(i)), "viewer", actor)
                for i in range(2, 27)
            ]
        )
        assert len(calls) <= single + 2


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("IDENT.non-canonical-wire-id", "WRITE.write-validated")
def test_registered_model_subject_ids_are_canonical():
    from rebac import resolve_subjects
    from spec.app.models import Key

    with security_world("definition spec/key {} definition spec/doc { relation viewer: spec/key }"):
        with pytest.raises(ValueError, match="Non-canonical subject"):
            write_relationships(
                [
                    RelationshipTuple(
                        ObjectRef("spec/doc", "1"), "viewer", SubjectRef.of("spec/key", "01")
                    )
                ]
            )
        write_relationships(
            [
                RelationshipTuple(
                    ObjectRef("spec/doc", "1"), "viewer", SubjectRef.of("spec/key", "1")
                )
            ]
        )
        assert active_relationship_model().objects.count() == 1
        key = Key.objects.create(pk=1)
        ref = SubjectRef.of("spec/key", "1")
        assert resolve_subjects([ref]) == {ref: key}


@pytest.mark.second_database
@pytest.mark.django_db(transaction=True, databases=["default", "second"])
@pytest.mark.contract("WRITE.write-validated", "IDENT.non-canonical-wire-id")
def test_canonical_validation_uses_relationship_write_alias(monkeypatch):
    from django.db import connections

    class OwnerRouter:
        def db_for_write(self, model, **hints):
            return "second"

    with (
        security_world(MODEL_ZED, using="second"),
        override_settings(DATABASE_ROUTERS=[OwnerRouter()]),
    ):
        with monkeypatch.context() as patch:
            # Different backend ranges make asking the wrong connection observable.
            # The aliases are distinct databases, configured at run level.
            patch.setattr(connections["default"].ops, "integer_field_range", lambda kind: (0, 0))
            write_relationships(
                [
                    RelationshipTuple(
                        ObjectRef("spec/doc", "1"), "viewer", SubjectRef.of("spec/person", "1")
                    )
                ]
            )
            assert active_relationship_model().objects.using("second").get().resource_id == "1"
