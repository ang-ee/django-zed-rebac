"""The first use of a materialized queryset by each reader, including empty results."""

from contextlib import nullcontext

import pytest
from asgiref.sync import async_to_sync
from django.db import connection
from django.db.models import Prefetch, prefetch_related_objects
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from rebac import (
    MissingActorError,
    ObjectRef,
    PermissionDenied,
    RelationshipTuple,
    SubjectRef,
    actor_context,
    evaluator_scope,
    sudo,
    system_context,
    write_relationships,
)
from rebac.field_visibility import redacted_fields
from spec.app.models import Doc, Folder
from spec.databases import route_to
from spec.security import security_world

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.contract("ENF.result-cache-handout"),
    pytest.mark.parametrize("layout", ["denormalized", "registry"]),
    pytest.mark.parametrize("reuse", [False, True], ids=["reuse-off", "reuse-on"]),
]

OWNER = SubjectRef.of("auth/user", "1")
GUEST = SubjectRef.of("auth/user", "2")
SCHEMA = """
definition auth/user {}
definition spec/folder {
    relation reader: auth/user
    permission read = reader
}
definition spec/doc {
    relation owner: auth/user
    relation viewer: auth/user
    permission read = (owner + viewer)
    permission read__label = owner
}
"""


@pytest.fixture(autouse=True)
def readers(settings, layout, reuse):
    settings.REBAC_LOCAL_BACKEND_STORAGE = layout
    settings.REBAC_EVALUATOR_SCOPE_REUSE = reuse
    with security_world(SCHEMA):
        with system_context(reason="held rows fixture"):
            Folder.objects.bulk_create([Folder(pk=1), Folder(pk=2)])
            Doc.objects.bulk_create(
                [
                    Doc(pk=1, folder_id=1),
                    Doc(pk=2, folder_id=2, parent_id=1, label="owner only"),
                    Doc(pk=3, folder_id=2, parent_id=2),
                ]
            )
        write_relationships(
            [
                RelationshipTuple(ObjectRef("spec/folder", "1"), "reader", OWNER),
                RelationshipTuple(ObjectRef("spec/folder", "2"), "reader", OWNER),
                RelationshipTuple(ObjectRef("spec/folder", "2"), "reader", GUEST),
                RelationshipTuple(ObjectRef("spec/doc", "1"), "owner", OWNER),
                RelationshipTuple(ObjectRef("spec/doc", "2"), "owner", OWNER),
                RelationshipTuple(ObjectRef("spec/doc", "2"), "viewer", GUEST),
                RelationshipTuple(ObjectRef("spec/doc", "3"), "owner", OWNER),
            ]
        )
        with evaluator_scope():
            yield


@pytest.mark.parametrize(
    ("first", "second"),
    [
        pytest.param(OWNER, GUEST, id="lose-row"),
        pytest.param(GUEST, OWNER, id="gain-row"),
        pytest.param(OWNER, OWNER, id="same-reader"),
        pytest.param(GUEST, GUEST, id="same-reader-empty"),
        pytest.param(
            OWNER,
            None,
            id="missing-reader",
            marks=pytest.mark.contract("ENF.strict-no-actor-raises"),
        ),
    ],
)
@pytest.mark.parametrize(
    "operation",
    [
        "list",
        "len",
        "bool",
        "in",
        "index",
        "slice",
        "step",
        "first",
        "repr",
        "contains",
        "count",
        "exists",
        "async-for",
        "acount",
        "aexists",
        "afirst",
        "acontains",
    ],
)
def test_first_use_of_held_rows(first, second, operation):
    row = Doc(pk=1)
    rows = Doc.objects.filter(pk=row.pk).order_by("pk")
    with actor_context(first):
        held = list(rows)
        assert held == ([row] if first == OWNER else [])

    async def collect():
        return [item async for item in rows]

    expected = [row] if second == OWNER else []
    with (
        actor_context(second) if second else nullcontext(),
        CaptureQueriesContext(connection) as statements,
        nullcontext() if second else pytest.raises(MissingActorError),
    ):
        match operation:
            case "list" | "async-for":
                delivered = list(rows) if operation == "list" else async_to_sync(collect)()
                assert delivered == expected
                if first == second and held:
                    assert delivered[0] is held[0]
            case "len":
                assert len(rows) == len(expected)
            case "bool":
                assert bool(rows) is bool(expected)
            case "in":
                assert (row in rows) is bool(expected)
            case "index" if second == GUEST:
                with pytest.raises(IndexError):
                    rows[0]
            case "index":
                assert rows[0] == row
            case "slice":
                assert rows[:1] == expected
            case "step":
                assert rows[::2] == expected
            case "first" | "afirst":
                result = rows.first() if operation == "first" else async_to_sync(rows.afirst)()
                assert result == (row if expected else None)
            case "repr":
                assert repr(rows) == f"<{type(rows).__name__} {expected!r}>"
            case "contains" | "acontains":
                found = (
                    rows.contains(row)
                    if operation == "contains"
                    else async_to_sync(rows.acontains)(row)
                )
                assert found is bool(expected)
            case "count" | "acount":
                count = rows.count() if operation == "count" else async_to_sync(rows.acount)()
                assert count == len(expected)
            case "exists" | "aexists":
                exists = rows.exists() if operation == "exists" else async_to_sync(rows.aexists)()
                assert exists is bool(expected)
            case _:
                pytest.fail(operation)
    if first == second:
        assert len(statements) == 0
    elif second is not None:
        assert len(statements) > 0


@pytest.mark.contract("ENF.pin-wins-over-ambient")
def test_actor_pin_keeps_instances_across_ambient_and_router_changes():
    rows = Doc.objects.with_actor(OWNER).filter(pk=1).order_by("pk")
    with actor_context(OWNER):
        (held,) = list(rows)
    # Only a new statement would need to consult the new route.
    with actor_context(GUEST), route_to("second"), CaptureQueriesContext(connection) as statements:
        assert rows[0] is held
    assert len(statements) == 0


@pytest.mark.contract("ENF.queryset-sudo-wins")
@pytest.mark.parametrize(("first", "second"), [(OWNER, GUEST), (GUEST, OWNER)])
def test_queryset_sudo_stays_pinned(first, second):
    rows = Doc.objects.sudo(reason="pinned read").order_by("pk")
    with actor_context(first):
        held = list(rows)
        assert [doc.pk for doc in held] == [1, 2, 3]
    with actor_context(second), CaptureQueriesContext(connection) as statements:
        delivered = list(rows)
    assert len(statements) == 0
    assert all(old is new for old, new in zip(held, delivered, strict=True))


@pytest.mark.parametrize(
    "block",
    [
        system_context,
        sudo,
        pytest.param(None, id="disabled", marks=pytest.mark.contract("ENF.disabled-querysets")),
    ],
)
@pytest.mark.parametrize("bypass_first", [True, False], ids=["leave", "enter"])
def test_bypass_changes_the_reader(block, bypass_first):
    rows = Doc.objects.order_by("pk")
    bypass = block(reason="elevated read") if block else override_settings(REBAC_ENABLED=False)
    # Disabling enforcement changes only the bypass flag for this same guest.
    with actor_context(GUEST):
        with bypass if bypass_first else nullcontext():
            held = list(rows)
            assert [doc.pk for doc in held] == ([1, 2, 3] if bypass_first else [2])
        with nullcontext() if bypass_first else bypass:
            assert [doc.pk for doc in rows] == ([2] if bypass_first else [1, 2, 3])


@pytest.mark.contract("ENF.field-redact", "ENF.effective-actor-observer")
def test_shared_row_is_stamped_and_redacted_for_its_new_reader():
    rows = Doc.objects.on_field_deny("redact").filter(pk=2).order_by("pk")
    with actor_context(OWNER):
        (held,) = list(rows)
        assert held.label == "owner only"
    with actor_context(GUEST):
        (delivered,) = list(rows)
    assert delivered == held and delivered is not held
    assert delivered.effective_actor(strict=True) == (GUEST, False)
    assert delivered.label is None
    assert redacted_fields(delivered) == {"label"}
    assert held.effective_actor(strict=True) == (OWNER, False)
    assert held.label == "owner only"


@pytest.mark.parametrize(
    "to_attr",
    [
        pytest.param(None, marks=pytest.mark.contract("ENF.related-manager-pin")),
        pytest.param("visible_docs", marks=pytest.mark.contract("ENF.caller-prefetch-own-scope")),
    ],
)
def test_new_reader_gets_new_parents_and_children(to_attr):
    lookup = (
        Prefetch("doc_set", queryset=Doc.objects.order_by("pk"), to_attr=to_attr)
        if to_attr
        else "doc_set"
    )
    rows = Folder.objects.order_by("pk").prefetch_related(lookup)
    with actor_context(OWNER):
        held = list(rows)
        assert {
            folder.pk: {
                doc.pk for doc in (folder.visible_docs if to_attr else folder.doc_set.all())
            }
            for folder in held
        } == {1: {1}, 2: {2, 3}}
    with actor_context(GUEST):
        (folder,) = list(rows)
        assert folder.pk == 2
        with CaptureQueriesContext(connection) as statements:
            (doc,) = folder.visible_docs if to_attr else folder.doc_set.all()
        assert len(statements) == 0
    assert doc.pk == 2
    assert folder.actor() == doc.actor() == GUEST


@pytest.mark.parametrize("shape", ["values", "values_list", "union", "none"])
def test_projections_combinations_and_none_follow_the_reader(shape):
    rows = Doc.objects.all()
    match shape:
        case "values":
            rows = rows.values("pk")
            owner, guest = [{"pk": 1}, {"pk": 2}, {"pk": 3}], [{"pk": 2}]
        case "values_list":
            rows = rows.values_list("pk", flat=True)
            owner, guest = [1, 2, 3], [2]
        case "union":
            rows = rows.filter(pk=1).union(rows.filter(pk__gte=2))
            owner, guest = [Doc(pk=1), Doc(pk=2), Doc(pk=3)], [Doc(pk=2)]
        case "none":
            rows = rows.none()
            owner, guest = [], []
    rows = rows.order_by("pk")
    with actor_context(OWNER):
        assert list(rows) == owner
    with actor_context(GUEST):
        assert list(rows) == guest


@pytest.mark.contract("ENF.no-cache-after-failure")
@pytest.mark.parametrize(
    "reader",
    [
        pytest.param(GUEST, id="guard", marks=pytest.mark.contract("ENF.select-related-guard")),
        pytest.param(None, id="missing", marks=pytest.mark.contract("ENF.strict-no-actor-raises")),
    ],
)
def test_failed_second_read_releases_the_first_result(reader):
    # Both readers may read doc 2, but only its owner may read its parent.
    rows = Doc.objects.filter(pk=2).order_by("pk").rebac_select_related("parent")
    with actor_context(OWNER):
        (held,) = list(rows)
        assert held.parent.pk == 1
    with (
        actor_context(reader) if reader else nullcontext(),
        pytest.raises(PermissionDenied, match="select_related")
        if reader
        else pytest.raises(MissingActorError),
    ):
        list(rows)
    with actor_context(OWNER), CaptureQueriesContext(connection) as statements:
        (again,) = list(rows)
    assert len(statements) > 0
    assert again == held and again is not held


@pytest.mark.contract("ENF.prefetched-manager")
def test_prefetch_supplied_children_remain_on_an_unpinned_parent():
    folder = Folder(pk=2)
    with actor_context(OWNER):
        prefetch_related_objects([folder], "doc_set")
    with actor_context(GUEST):
        with CaptureQueriesContext(connection) as statements:
            assert {doc.pk for doc in folder.doc_set.all()} == {2, 3}
        assert len(statements) == 0
        assert [doc.pk for doc in folder.doc_set.order_by("pk")] == [2]


@pytest.mark.contract("ENF.repin-keeps-held", "ENF.prefetched-manager")
def test_repin_keeps_loaded_field_forward_relation_and_prefetch():
    rows = (
        Doc.objects.filter(pk=2)
        .on_field_deny("redact")
        .order_by("pk")
        .select_related("parent")
        .prefetch_related("doc_set")
    )
    with actor_context(OWNER):
        (doc,) = list(rows)
        parent = doc.parent
    with actor_context(GUEST), CaptureQueriesContext(connection) as statements:
        doc.with_actor(GUEST)
        assert doc.label == "owner only"
        assert doc.parent is parent
        assert [child.pk for child in doc.doc_set.all()] == [3]
    assert len(statements) == 0
