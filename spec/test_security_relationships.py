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
            assert list(
                Doc.objects.with_actor(SubjectRef.of("spec/person", "1")).values_list(
                    "pk", flat=True
                )
            ) == ([1] if trusted else [])


@pytest.mark.django_db(transaction=True)
@pytest.mark.slow
@pytest.mark.contract("WRITE.duplicate-write", "WRITE.caveated-any-write-path")
def test_relationship_identity_migration_keeps_highest_write_and_reports(caplog):
    """Upgrade old duplicate identities in both physical relationship tables."""
    from django.core.management import call_command
    from django.db import IntegrityError, transaction

    from rebac.models import Relationship, RelationshipRegistry

    migrated = False
    try:
        call_command("migrate", "rebac", "0010", verbosity=0)
        survivors = {}
        for model in (Relationship, RelationshipRegistry):
            for name, xid in (("old", 1), ("new", 7), ("tie", 7)):
                row = model.objects.create(
                    resource_type="spec/item",
                    resource_id="1",
                    relation="viewer",
                    subject_type="spec/person",
                    subject_id="1",
                    caveat_name=name,
                    caveat_context={"flag": name == "tie"},
                    written_at_xid=xid,
                )
                survivors[model] = row.pk
        call_command("migrate", "rebac", "0012", verbosity=0)
        migrated = True
        for model in (Relationship, RelationshipRegistry):
            kept = model.objects.get()
            assert kept.pk == survivors[model]
            assert kept.caveat_name == "tie"
            assert kept.caveat_context == {"flag": True}
            assert f"Collapsed {model.__name__} identity" in caplog.text
            with transaction.atomic(), pytest.raises(IntegrityError):
                model.objects.create(
                    resource_type="spec/item",
                    resource_id="1",
                    relation="viewer",
                    subject_type="spec/person",
                    subject_id="1",
                    caveat_name="different",
                )
    finally:
        if not migrated:
            call_command("migrate", "rebac", "0012", verbosity=0)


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
