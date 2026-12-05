"""Two real stores: wrong-alias decisions have observably different answers."""

from contextlib import ExitStack
from copy import deepcopy

import pytest
from django.core import checks
from django.db.models import Exists, OuterRef, Subquery

from rebac import (
    ObjectRef,
    PermissionDenied,
    RelationshipTuple,
    SubjectRef,
    actor_context,
    backend,
    check_new,
    write_relationships,
)
from rebac.field_visibility import redacted_fields
from spec.app.models import Doc, Key
from spec.databases import route_to
from spec.scenarios.data import Row, Subject
from spec.scenarios.library import materialize
from spec.scenarios.review import FLAG, edge, world
from spec.surfaces.all_reads import normalized
from spec.surfaces.library import observation_scope
from spec.surfaces.spicedb import SpiceDB

pytestmark = [
    pytest.mark.second_database,
    pytest.mark.django_db(transaction=True, databases=["default", "second"]),
    pytest.mark.spicedb,
    pytest.mark.contract("ROUTE.one-alias-per-statement", "ROUTE.queryset-alias"),
]

SCHEMA = (
    FLAG
    + """
definition auth/user {}
definition spec/folder {
    relation viewer: auth/user
    permission read = viewer
    permission write = viewer
}
definition spec/doc {
    relation viewer: auth/user | auth/user with flag
    relation folder: spec/folder // rebac:field=folder
    relation global: spec/folder // rebac:const=1
    permission read = (viewer + global->read)
    permission read__folder = viewer
    permission write = viewer
    permission delete = viewer
    permission create = folder->read
}
"""
)


@pytest.fixture
def stores(oracle_channel, request):
    oracles = {}
    schema = SCHEMA
    if getattr(request, "param", None) == "fields":
        schema = schema.replace(
            "permission read__folder = viewer",
            "permission read__folder = global->read\n    permission read__label = viewer",
        )
    with ExitStack() as stack:
        for alias, owner, direct in (("default", "1", "1"), ("second", "2", "2")):
            scenario = world(
                schema,
                [
                    edge(f"spec/folder:1#viewer@auth/user:{owner}"),
                    edge(f"spec/doc:{direct}#viewer@auth/user:1"),
                    edge(f"spec/doc:{direct}#viewer@auth/user:2"),
                    edge(
                        "spec/doc:3#viewer@auth/user:3",
                        caveat="flag",
                        context=(("on", alias == "second"),),
                    ),
                ],
                [
                    Row("spec/folder", "1"),
                    *(Row("spec/doc", str(i), folder="1") for i in range(1, 4)),
                ],
                projected=[
                    *(edge(f"spec/doc:{i}#global@spec/folder:1") for i in range(1, 4)),
                    *(edge(f"spec/doc:{i}#folder@spec/folder:1") for i in range(1, 4)),
                ],
            )
            oracles[alias] = SpiceDB(oracle_channel)
            oracles[alias].materialize(scenario)
            stack.enter_context(materialize(scenario, using=alias))
            Key.objects.using(alias).bulk_create(Key(pk=i) for i in range(1, 4))
        yield oracles


@pytest.mark.contract("ROUTE.nested-queryset-alias", "ROUTE.post-fetch-on-read-alias")
@pytest.mark.parametrize("shape", ["in", "exists", "subquery", "query", "deepcopy"])
def test_nested_query_uses_statement_database(stores, shape):
    with observation_scope(), route_to("default"):
        for user_id in ("1", "2", "3"):
            actor = SubjectRef.of("auth/user", user_id)
            # No .using() on the inner query. Resolve once on default, and reuse
            # the same expression on each connection, including back on default.
            inner = Doc.objects.with_actor(actor).values("pk")
            outer = Key.objects.all()
            if shape == "in":
                outer = outer.filter(pk__in=inner)
            elif shape == "query":
                outer = outer.filter(pk__in=inner.query)
            elif shape == "deepcopy":
                outer = outer.filter(pk__in=deepcopy(inner))
            elif shape == "exists":
                outer = outer.filter(Exists(inner.filter(pk=OuterRef("pk"))))
            else:
                outer = outer.annotate(
                    selected=Subquery(inner.filter(pk=OuterRef("pk"))[:1])
                ).filter(selected__isnull=False)
            for alias in ("default", "second", "default", "second"):
                expected = stores[alias].resources(
                    Subject("auth/user", user_id), "read", "spec/doc"
                )
                observed = {str(pk) for pk in outer.using(alias).values_list("pk", flat=True)}
                assert observed == expected, (shape, user_id, alias, observed, expected)


@pytest.mark.contract("ROUTE.nested-queryset-alias", "ROUTE.post-fetch-on-read-alias")
@pytest.mark.parametrize("stores", ["fields"], indirect=True)
def test_nested_field_gate_rechecked_per_database(stores):
    actor = SubjectRef.of("auth/user", "1")
    with observation_scope(), route_to("default"):
        inner = (
            Doc.objects.with_actor(actor)
            .on_field_deny("redact")
            .filter(pk=OuterRef("pk"))
            .values("folder_id")
        )
        outer = Key.objects.annotate(folder=Subquery(inner[:1])).order_by("pk")
        # Raw projections require a row-independent field grant: default has
        # that grant; second does not. A checked expression cannot carry that
        # permission from one connection into another.
        for alias in ("default", "second", "default"):
            if alias == "second":
                with pytest.raises(PermissionDenied):
                    list(outer.using(alias).values_list("pk", "folder"))
            else:
                assert list(outer.using(alias).values_list("pk", "folder")) == [
                    (1, 1),
                    (2, 1),
                    (3, 1),
                ]
        query = Doc.objects.with_actor(actor).on_field_deny("redact")
        safe = query.annotate(safe_label=query.readable("label")).filter(pk=OuterRef("pk"))
        projected = Key.objects.annotate(label=Subquery(safe.values("safe_label")[:1]))
        for alias in ("default", "second", "default", "second"):
            granted = stores[alias].resources(Subject("auth/user", "1"), "read__label", "spec/doc")
            assert dict(projected.using(alias).values_list("pk", "label")) == {
                id_: f"doc-{id_}" if str(id_) in granted else None for id_ in (1, 2, 3)
            }


@pytest.mark.contract("ROUTE.backend-default-routing", "ROUTE.instance-read-question")
def test_explicit_and_routed_reads_use_store_facts(stores):
    with observation_scope():
        for alias in ("second", "default", "second"):
            for user_id in ("1", "2", "3"):
                actor = SubjectRef.of("auth/user", user_id)
                subject = Subject("auth/user", user_id)
                expected = stores[alias].resources(subject, "read", "spec/doc")
                query = Doc.objects.using(alias).with_actor(actor)
                assert {str(row.pk) for row in query} == expected
                assert (
                    backend().held(
                        subject=actor,
                        action="read",
                        resource_type="spec/doc",
                        ids=["1", "2", "3"],
                        using=alias,
                    )
                    == expected
                )
                assert backend().held_many(
                    subject=actor,
                    actions=["read"],
                    resource_type="spec/doc",
                    ids=["1", "2", "3"],
                    using=alias,
                ) == {"read": expected}
                for row in query.on_field_deny("redact"):
                    allowed = (
                        stores[alias].decision(subject, "read__folder", "spec/doc", str(row.pk))[0]
                        == "HAS_PERMISSION"
                    )
                    assert redacted_fields(row) == (
                        frozenset() if allowed else frozenset({"folder"})
                    )
                    assert row.folder_id == (1 if allowed else None)
                    assert normalized(row.check_access("read")) == stores[alias].decision(
                        subject, "read", "spec/doc", str(row.pk)
                    )
                with route_to(alias):
                    assert {str(row.pk) for row in Doc.objects.with_actor(actor)} == expected
                    assert (
                        set(
                            backend().accessible(
                                subject=actor, action="read", resource_type="spec/doc"
                            )
                        )
                        == expected
                    )
                    for id_ in ("1", "2", "3"):
                        assert normalized(
                            backend().check_access(
                                subject=actor, action="read", resource=ObjectRef("spec/doc", id_)
                            )
                        ) == stores[alias].decision(subject, "read", "spec/doc", id_)
                    assert not [
                        issue
                        for issue in checks.run_checks(tags=["rebac"], databases=[alias])
                        if issue.id == "rebac.E015"
                    ]


@pytest.mark.contract(
    "ROUTE.write-gates-write-alias", "ROUTE.cleanup-alias", "ROUTE.backend-default-routing"
)
def test_writes_and_candidate_gates_follow_routed_store(stores):
    actor = SubjectRef.of("auth/user", "2")
    with observation_scope(), route_to("second"), actor_context(actor):
        assert check_new(
            subject=actor,
            action="create",
            resource_type="spec/doc",
            relationships={"folder": [SubjectRef.of("spec/folder", "1")]},
        ).allowed
        created = Doc.objects.create(pk=4, folder_id=1)
        assert created.pk == 4
        with route_to("default"):
            assert not check_new(
                subject=actor,
                action="create",
                resource_type="spec/doc",
                relationships={"folder": [SubjectRef.of("spec/folder", "1")]},
            ).allowed
            with pytest.raises(PermissionDenied):
                Doc.objects.create(pk=4, folder_id=1)
        # Tuple writes, updates and cleanup all stay in the same store.
        tuple_ = RelationshipTuple(ObjectRef("spec/doc", "4"), "viewer", actor)
        write_relationships([tuple_])
        assert Doc.objects.filter(pk=4).update(parent_id=1) == 1
        assert Doc.objects.get(pk=4).parent_id == 1
        assert (
            not Doc.objects.using("default")
            .system_context(reason="route control")
            .filter(pk=4)
            .exists()
        )
        Doc.objects.get(pk=4).delete()
        assert not backend().held(
            subject=actor, action="viewer", resource_type="spec/doc", ids=["4"]
        )
        # A preexisting default row and its grants survive second-store cleanup.
        with route_to("default"):
            assert (
                backend()
                .check_access(subject=actor, action="viewer", resource=ObjectRef("spec/doc", "1"))
                .allowed
            )
