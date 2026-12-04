"""One explicit test per reconciliation divergence D1-D14.

These intentionally compare different contracts. Generated SEM cases never
route through these exceptions. Every oracle error is checked, never skipped.
"""

from dataclasses import replace
from io import StringIO

import grpc
import pytest
from authzed.api import v1
from authzed.api.v1.permission_service_pb2 import LOOKUP_PERMISSIONSHIP_CONDITIONAL_PERMISSION
from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command

from rebac import (
    CaveatUnsupportedError,
    CheckItem,
    ObjectRef,
    PermissionDepthExceeded,
    RelationshipTuple,
    SchemaError,
    SubjectRef,
    app_settings,
    backend,
    check_new,
    write_relationships,
)
from rebac.backends import reset_backend
from rebac.models import Relationship, RelationshipRegistry, SchemaOverride, SchemaPermission
from rebac.testing import install_schema
from spec.scenarios.data import Row, Subject
from spec.scenarios.divergences import BASIC, FLAG, recursive_chain
from spec.scenarios.language import FUTURE, HAS, NO, PAST, STRANGER, USER
from spec.scenarios.library import materialize
from spec.scenarios.review import edge, world
from spec.security import security_world
from spec.surfaces import library
from spec.surfaces.spicedb import SpiceDB, object_ref, subject_ref

pytestmark = [
    pytest.mark.django_db(transaction=True, databases="__all__"),
    pytest.mark.spicedb,
    pytest.mark.slow,
]


def ref(actor=USER):
    return SubjectRef.of(actor.type, actor.id, actor.relation)


def accessible(actor=USER, *, type_="spec/doc", action="read", context=None):
    return set(
        backend().accessible(
            subject=ref(actor), action=action, resource_type=type_, context=context
        )
    )


def depth_error(function, *args):
    with pytest.raises(grpc.RpcError) as caught:
        function(*args)
    assert caught.value.code() == grpc.StatusCode.FAILED_PRECONDITION
    assert "depth" in caught.value.details().lower()


@pytest.mark.contract("DIV.depth-check-raises", "DIV.depth-scope-lower-bound")
def test_d1_depth_bound(oracle_channel):
    depth = app_settings.REBAC_DEPTH_LIMIT + 2
    scenario = recursive_chain(depth)
    target = str(depth + 1)
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    assert oracle.decision(USER, "read", "spec/doc", target) == HAS
    with materialize(scenario), library.observation_scope():
        with pytest.raises(PermissionDepthExceeded):
            library.decision(USER, "read", "spec/doc", target)
        listed = accessible()
        assert listed == {str(i) for i in range(1, app_settings.REBAC_DEPTH_LIMIT + 2)}
        assert library.resources(USER, "read", "spec/doc") == listed
        assert listed < oracle.resources(USER, "read", "spec/doc")


@pytest.mark.contract("DIV.cycle-closure-exact", "DIV.cycle-self-fk", "DIV.cycle-mutual-recursion")
def test_d2_data_cycles(oracle_channel):
    differences = []
    for field in (False, True):
        scenario = recursive_chain(1, field=field, cycle=True)
        type_ = "spec/folder" if field else "spec/doc"
        oracle = SpiceDB(oracle_channel)
        oracle.materialize(scenario)
        depth_error(oracle.decision, STRANGER, "read", type_, "1")
        with materialize(scenario), library.observation_scope():
            assert library.decision(USER, "read", type_, "2") == HAS
            if field:
                try:
                    answer = library.decision(STRANGER, "read", type_, "1")
                except PermissionDepthExceeded:
                    pass
                else:
                    differences.append(
                        f"self-FK cycle: expected PermissionDepthExceeded, got {answer}"
                    )
                with pytest.raises(PermissionDepthExceeded):
                    backend().check_bulk_permissions(
                        [
                            CheckItem(
                                subject=ref(STRANGER), action="read", resource=ObjectRef(type_, "1")
                            )
                        ]
                    )
            else:
                assert library.decision(STRANGER, "read", type_, "1") == NO
            assert accessible(STRANGER, type_=type_) == set()
            assert library.resources(STRANGER, "read", type_) == set()
    nested = world(
        """
    definition auth/user {}
    definition spec/group {
        relation member: auth/user | spec/group#member
        permission read = member
    }
    """,
        [
            edge("spec/group:1#member@spec/group:2#member"),
            edge("spec/group:2#member@spec/group:1#member"),
            edge("spec/group:2#member@auth/user:1"),
        ],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(nested)
    depth_error(oracle.decision, STRANGER, "read", "spec/group", "1")
    with materialize(nested), library.observation_scope():
        assert library.decision(USER, "read", "spec/group", "1") == HAS
        assert library.decision(STRANGER, "read", "spec/group", "1") == NO
    mutual = world(
        """
    definition auth/user {}
    definition spec/group {
        relation other: spec/org
        relation reader: auth/user
        permission read = (reader + other->read)
    }
    definition spec/org {
        relation other: spec/group
        relation reader: auth/user
        permission read = (reader + other->read)
    }
    """,
        [edge("spec/group:1#other@spec/org:1"), edge("spec/org:1#other@spec/group:1")],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(mutual)
    depth_error(oracle.decision, STRANGER, "read", "spec/group", "1")
    with materialize(mutual), library.observation_scope():
        try:
            answer = library.decision(STRANGER, "read", "spec/group", "1")
        except PermissionDepthExceeded:
            pass
        else:
            differences.append(f"mutual cycle: expected PermissionDepthExceeded, got {answer}")
        assert accessible(STRANGER, type_="spec/group") == set()
    assert not differences, "\n".join(differences)


@pytest.mark.contract("DIV.e016-refused")
def test_d3_refused_recursive_components(oracle_channel):
    for expression in ("(reader - parent->read)", "(reader + (parent->read + parent->read))"):
        text = """
        definition auth/user {}
        definition spec/doc {
            relation reader: auth/user
            relation parent: spec/doc
            permission read = EXPRESSION
        }
        """.replace("EXPRESSION", expression)
        oracle = SpiceDB(oracle_channel)
        oracle.schema.WriteSchema(v1.WriteSchemaRequest(schema=text), **oracle.rpc)
        with security_world(BASIC):
            with pytest.raises(SchemaError, match=r"rebac\.E016"):
                install_schema(text)
                library.decision(USER, "read", "spec/doc", "1")


@pytest.mark.contract("DIV.expiring-override")
def test_d4_expiring_override(oracle_channel, tmp_path, monkeypatch):
    scenario = world(
        BASIC,
        [edge("spec/doc:1#reader@auth/user:1"), edge("spec/doc:1#blocked@auth/user:1")],
        [Row("spec/doc", "1")],
    )
    source = tmp_path / "permissions.zed"
    source.write_text(BASIC)
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    with materialize(scenario):
        # Overrides target persisted schema rows, not install_schema's manual policy.
        call_command("rebac", "sync", stdout=StringIO(), stderr=StringIO())
        reset_backend()
        target = SchemaPermission.objects.get(definition__resource_type="spec/doc", name="read")
        override = SchemaOverride.objects.create(
            kind=SchemaOverride.KIND_DISABLE,
            target_ct=ContentType.objects.get_for_model(SchemaPermission),
            target_pk=target.pk,
            expression="blocked",
            reason="spec expiring policy",
            expires_at=FUTURE,
        )
        for expiry, expression, expected in (
            (FUTURE, "(reader - blocked)", NO),
            (PAST, "reader", HAS),
        ):
            override.expires_at = expiry
            override.save(update_fields=["expires_at"])
            oracle = SpiceDB(oracle_channel)
            oracle.materialize(
                replace(
                    scenario, schema_text=BASIC.replace("read = reader", "read = " + expression)
                )
            )
            with library.observation_scope():
                assert (
                    library.decision(USER, "read", "spec/doc", "1")
                    == oracle.decision(USER, "read", "spec/doc", "1")
                    == expected
                )
                assert accessible() == oracle.resources(USER, "read", "spec/doc")


@pytest.mark.contract("DIV.check-new")
def test_d5_proposed_resource(oracle_channel):
    text = """
    definition auth/user {}
    definition spec/folder {
        relation writer: auth/user
        permission write = writer
    }
    definition spec/doc {
        relation folder: spec/folder
        permission create = folder->write
    }
    """
    scenario = world(text, [edge("spec/folder:1#writer@auth/user:1")], [Row("spec/folder", "1")])
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope():
        assert check_new(
            subject=ref(),
            action="create",
            resource_type="spec/doc",
            relationships={"folder": [SubjectRef.of("spec/folder", "1")]},
        ).allowed
        assert not check_new(
            subject=ref(STRANGER),
            action="create",
            resource_type="spec/doc",
            relationships={"folder": [SubjectRef.of("spec/folder", "1")]},
        ).allowed
        assert library.decision(USER, "create", "spec/doc", "99") == NO
        assert oracle.decision(USER, "create", "spec/doc", "99") == NO
        assert not accessible(action="create")


@pytest.mark.contract("DIV.prune-stale-deletes-tuples")
def test_d6_prune_stale(oracle_channel, tmp_path, monkeypatch):
    source = tmp_path / "permissions.zed"
    source.write_text(BASIC)
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(world(BASIC, [edge("spec/doc:1#reader@auth/user:1")]))
    reduced = "definition auth/user {}\ndefinition spec/doc {}\n"
    with pytest.raises(grpc.RpcError) as refusal:
        oracle.schema.WriteSchema(v1.WriteSchemaRequest(schema=reduced), **oracle.rpc)
    assert refusal.value.code() == grpc.StatusCode.INVALID_ARGUMENT
    try:
        call_command("rebac", "sync", stdout=StringIO(), stderr=StringIO())
        write_relationships([RelationshipTuple(ObjectRef("spec/doc", "1"), "reader", ref())])
        assert library.decision(USER, "read", "spec/doc", "1") == HAS
        source.write_text(reduced)
        call_command(
            "rebac", "sync", prune_stale=True, yes=True, stdout=StringIO(), stderr=StringIO()
        )
        assert not Relationship.objects.for_resource("spec/doc", "1").exists()
        assert not RelationshipRegistry.objects.for_resource("spec/doc", "1").exists()
        assert library.decision(USER, "read", "spec/doc", "1") == NO
    finally:
        reset_backend()
        call_command("flush", interactive=False, verbosity=0)


@pytest.mark.contract("DIV.unlisted-pinned-id-subject")
def test_d7_pinned_id(oracle_channel):
    text = """
    definition auth/user {}
    definition spec/person {}
    definition spec/group {
        relation member: auth/user
    }
    definition spec/doc {
        relation viewer: spec/person:alice | spec/group:admins#member
        permission read = viewer
    }
    """
    scenario = world(
        text,
        [
            edge("spec/doc:1#viewer@spec/group:admins#member"),
            edge("spec/group:admins#member@auth/user:1"),
        ],
    )
    oracle = SpiceDB(oracle_channel)
    with pytest.raises(grpc.RpcError) as refusal:
        oracle.materialize(scenario)
    assert refusal.value.code() == grpc.StatusCode.INVALID_ARGUMENT
    oracle.materialize(
        replace(
            scenario,
            schema_text=text.replace("spec/person:alice", "spec/person").replace(
                "spec/group:admins#", "spec/group#"
            ),
        )
    )
    with materialize(scenario), library.observation_scope():
        assert (
            library.decision(USER, "read", "spec/doc", "1")
            == oracle.decision(USER, "read", "spec/doc", "1")
            == HAS
        )
    with materialize(scenario):
        for actor in (
            SubjectRef.of("spec/person", "bob"),
            SubjectRef.of("spec/group", "other", "member"),
        ):
            with pytest.raises(ValueError):
                write_relationships(
                    [RelationshipTuple(ObjectRef("spec/doc", "1"), "viewer", actor)]
                )


@pytest.mark.contract("DIV.unlisted-same-object-cycle")
def test_d8_same_object_fixed_point(oracle_channel):
    scenario = world(
        BASIC.replace(
            "permission read = reader",
            "permission read = (other + reader)\n    permission other = read",
        ),
        [edge("spec/doc:1#reader@auth/user:1")],
        [Row("spec/doc", "1")],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    depth_error(oracle.decision, STRANGER, "read", "spec/doc", "1")
    with materialize(scenario), library.observation_scope():
        assert library.decision(USER, "other", "spec/doc", "1") == HAS
        assert library.decision(STRANGER, "read", "spec/doc", "1") == NO
        assert accessible() == {"1"}
        assert accessible(STRANGER) == set()


@pytest.mark.contract("DIV.unlisted-ipaddress")
def test_d9_ipaddress(oracle_channel):
    text = FLAG.replace(
        "flag(on bool) { on }", "flag(ip ipaddress, cidr string) { ip.in_cidr(cidr) }"
    )
    scenario = world(
        text, [edge("spec/doc:1#reader@auth/user:1", caveat="flag")], [Row("spec/doc", "1")]
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    context = {"ip": "10.0.0.1", "cidr": "10.0.0.0/8"}
    assert oracle.decision(USER, "read", "spec/doc", "1", context) == HAS
    with materialize(scenario), library.observation_scope():
        assert library.decision(USER, "read", "spec/doc", "1") == (
            "CONDITIONAL_PERMISSION",
            ("cidr", "ip"),
        )
        with pytest.raises(CaveatUnsupportedError):
            library.decision(USER, "read", "spec/doc", "1", context)
        with pytest.raises(CaveatUnsupportedError):
            backend().check_bulk_permissions(
                [CheckItem(ref(), "read", ObjectRef("spec/doc", "1"), context)]
            )
        with pytest.raises(CaveatUnsupportedError):
            accessible(context=context)
        assert library.resources(USER, "read", "spec/doc") == set()


@pytest.mark.contract("DIV.unlisted-unknown-type-action")
def test_d10_unknown_names(oracle_channel):
    differences = []
    scenario = world(BASIC, [edge("spec/doc:1#reader@auth/user:1")], [Row("spec/doc", "1")])
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope():
        for actor, action, type_ in (
            (USER, "read", "spec/missing"),
            (USER, "missing", "spec/doc"),
            (Subject("spec/missing", "1"), "read", "spec/doc"),
        ):
            arguments = dict(subject=ref(actor), action=action, resource=ObjectRef(type_, "1"))
            result = backend().check_access(**arguments)
            assert result.result.value == "NO_PERMISSION"
            if not result.reason:
                differences.append(f"point {arguments}: missing diagnostic reason")
            bulk = backend().check_bulk_permissions([CheckItem(**arguments)])
            assert bulk[0].result == result.result
            if not bulk[0].reason:
                differences.append(f"bulk {arguments}: missing diagnostic reason")
            assert accessible(actor, type_=type_, action=action) == set()
            assert (
                backend().held(subject=ref(actor), action=action, resource_type=type_, ids=["1"])
                == set()
            )
            assert backend().held_many(
                subject=ref(actor), actions=[action], resource_type=type_, ids=["1"]
            ) == {action: set()}
            assert (
                list(
                    backend().lookup_subjects(
                        resource=ObjectRef(type_, "1"), action=action, subject_type=actor.type
                    )
                )
                == []
            )
            if type_ == "spec/doc":
                assert library.resources(actor, action, type_) == set()
            with pytest.raises(grpc.RpcError) as remote:
                oracle.decision(actor, action, type_, "1")
            assert remote.value.code() == grpc.StatusCode.FAILED_PRECONDITION

    assert not differences, "\n".join(differences)


@pytest.mark.contract("SEM.caveat-none-missing", "SEM.caveat-pinned-precedence")
def test_d11_null_context(oracle_channel):
    scenario = world(FLAG, [edge("spec/doc:1#reader@auth/user:1", caveat="flag")])
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with pytest.raises(grpc.RpcError) as remote:
        oracle.decision(USER, "read", "spec/doc", "1", {"on": None})
    # The pinned server uses either status depending on its caveat dispatch path;
    # both reject the same null value rather than returning a permissionship.
    assert remote.value.code() in {grpc.StatusCode.UNKNOWN, grpc.StatusCode.INVALID_ARGUMENT}
    assert "bool value is required" in remote.value.details()
    with materialize(scenario):
        assert library.decision(USER, "read", "spec/doc", "1", {"on": None}) == (
            "CONDITIONAL_PERMISSION",
            ("on",),
        )
    pinned = replace(scenario, facts=(replace(scenario.facts[0], context=(("on", None),)),))
    rejected = SpiceDB(oracle_channel)
    with pytest.raises(grpc.RpcError) as remote:
        rejected.materialize(pinned)
    assert remote.value.code() in {grpc.StatusCode.UNKNOWN, grpc.StatusCode.INVALID_ARGUMENT}
    assert "bool value is required" in remote.value.details()
    with materialize(pinned):
        assert library.decision(USER, "read", "spec/doc", "1", {"on": True}) == (
            "CONDITIONAL_PERMISSION",
            ("on",),
        )


@pytest.mark.contract("DIV.unlisted-enumeration-definite")
def test_d12_definite_enumeration(oracle_channel):
    scenario = world(
        FLAG, [edge("spec/doc:1#reader@auth/user:1", caveat="flag")], [Row("spec/doc", "1")]
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    resources = list(
        oracle.permissions.LookupResources(
            v1.LookupResourcesRequest(
                consistency=v1.Consistency(fully_consistent=True),
                resource_object_type="spec/doc",
                permission="read",
                subject=subject_ref(USER),
            ),
            **oracle.rpc,
        )
    )
    subjects = list(
        oracle.permissions.LookupSubjects(
            v1.LookupSubjectsRequest(
                consistency=v1.Consistency(fully_consistent=True),
                resource=object_ref("spec/doc", "1"),
                permission="read",
                subject_object_type="auth/user",
            ),
            **oracle.rpc,
        )
    )
    assert [(r.resource_object_id, r.permissionship) for r in resources] == [
        ("1", LOOKUP_PERMISSIONSHIP_CONDITIONAL_PERMISSION)
    ]
    assert [(r.subject.subject_object_id, r.subject.permissionship) for r in subjects] == [
        ("1", LOOKUP_PERMISSIONSHIP_CONDITIONAL_PERMISSION)
    ]
    with materialize(scenario), library.observation_scope():
        assert library.decision(USER, "read", "spec/doc", "1") == (
            "CONDITIONAL_PERMISSION",
            ("on",),
        )
        assert accessible() == set()
        assert library.resources(USER, "read", "spec/doc") == set()
        assert not library.subjects("read", "spec/doc", "1", "auth/user").members
        assert (
            backend().held(subject=ref(), action="read", resource_type="spec/doc", ids=["1"])
            == set()
        )
        assert backend().held_many(
            subject=ref(), actions=["read"], resource_type="spec/doc", ids=["1"]
        ) == {"read": set()}
        assert accessible(context={"on": True}) == {"1"}
        assert library.subjects(
            "read", "spec/doc", "1", "auth/user", context={"on": True}
        ).members == {USER}


@pytest.mark.contract("DIV.unlisted-subject-relation-permission")
def test_d13_permission_subject_refused(oracle_channel):
    text = """
    definition auth/user {}
    definition spec/group {
        relation member: auth/user
        permission view = member
    }
    definition spec/doc {
        relation reader: spec/group#view
        permission read = reader
    }
    """
    scenario = world(
        text, [edge("spec/doc:1#reader@spec/group:1#view"), edge("spec/group:1#member@auth/user:1")]
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    assert oracle.decision(USER, "read", "spec/doc", "1") == HAS
    with security_world(BASIC):
        with pytest.raises(SchemaError, match="relation"):
            install_schema(text)
    relation_only = world(text.replace("spec/group#view", "spec/group#member"))
    with materialize(relation_only):
        with pytest.raises(ValueError):
            write_relationships(
                [
                    RelationshipTuple(
                        ObjectRef("spec/doc", "1"),
                        "reader",
                        SubjectRef.of("spec/group", "1", "view"),
                    )
                ]
            )


@pytest.mark.contract("SEM.wildcard-not-subject-set-actor", "SEM.wildcard-under-exclusion")
def test_d14_qualified_wildcards(oracle_channel):
    actor = Subject("spec/group", "1", "member")
    scenario = world(
        """
    definition auth/user {}
    definition spec/group {
        relation member: auth/user
    }
    definition spec/doc {
        relation viewer: spec/group#member
        relation public: spec/group:*
        permission open = public
        permission excluded = (viewer - public)
        permission required = (viewer & public)
        permission reversed = (public & viewer)
    }
    """,
        [edge("spec/doc:1#viewer@spec/group:1#member"), edge("spec/doc:1#public@spec/group:*")],
        [Row("spec/doc", "1")],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope():
        for name, expected, remote in (
            ("open", NO, HAS),
            ("excluded", NO, NO),
            ("required", HAS, HAS),
            ("reversed", NO, HAS),
        ):
            assert library.decision(actor, name, "spec/doc", "1") == expected
            assert oracle.decision(actor, name, "spec/doc", "1") == remote
            assert (
                accessible(actor, action=name)
                == library.resources(actor, name, "spec/doc")
                == oracle.resources(actor, name, "spec/doc")
            )
            assert actor not in library.subjects(name, "spec/doc", "1", "spec/group").members
        assert actor in oracle.subjects("excluded", "spec/doc", "1", "spec/group", "member").members
        assert (
            actor
            not in oracle.subjects("required", "spec/doc", "1", "spec/group", "member").members
        )
