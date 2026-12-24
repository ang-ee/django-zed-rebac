"""A caller-supplied Prefetch level delivers display rows under REBAC_DISPLAY_FIELDS (ENF.display-fields-prefetch)."""

import pytest
from django.contrib.contenttypes.models import ContentType
from django.contrib.contenttypes.prefetch import GenericPrefetch
from django.db import connection
from django.db.models import Exists, F, OuterRef, Prefetch, Subquery
from django.test.utils import CaptureQueriesContext

from rebac import (
    ObjectRef,
    PermissionDenied,
    RelationshipTuple,
    actor_context,
    backend,
    display,
    evaluator_scope,
    system_context,
    write_relationships,
)
from rebac.field_visibility import omitted_fields, redacted_fields
from spec.app.models import CodedFolder, Doc, Folder, FolderProfile
from spec.security import security_world
from spec.test_query_consumption import ACTOR, ADMISSION_SCHEMA, admission_world  # noqa: F401

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.spicedb,
    pytest.mark.contract("ENF.display-fields-prefetch"),
]

PROFILE_SCHEMA = """
definition auth/user {}
definition spec/folder {
    relation reader: auth/user
    permission read = reader
    permission write = nil
}
definition spec/folderprofile {
    relation reader: auth/user
    permission read = reader
    permission write = nil
}
definition spec/doc { permission read = authenticated }
"""
GATED_PARENT_SCHEMA = ADMISSION_SCHEMA.replace(
    "permission write = nil", "permission write = nil\n    permission read__parent = nil"
)
GATED_FOLDER_SCHEMA = ADMISSION_SCHEMA.replace(
    "definition spec/doc { permission read = authenticated }",
    "definition spec/doc {\n    permission read = authenticated\n    permission read__folder = nil\n}",
)
CODED_SCHEMA = """
definition auth/user {}
definition spec/codedfolder {
    relation reader: auth/user
    permission read = reader
    permission write = nil
}
"""


def prefetched_folders(folders, ids=(2, 4, 5), **prefetch):
    """Docs with their folder read by an explicit prefetch level of ``folders``."""
    rows = Doc.objects.filter(pk__in=ids).order_by("pk").with_actor(ACTOR)
    return list(rows.prefetch_related(Prefetch("folder", queryset=folders, **prefetch)))


def folders_under(parent):
    """The keys of the folders under ``parent``, read through the base manager."""
    return Folder._base_manager.filter(parent_id=parent).values("pk")


def unread(pk, resource_type="spec/folder"):
    backend().delete_relationship(
        RelationshipTuple(ObjectRef(resource_type, str(pk)), "reader", ACTOR)
    )


@pytest.fixture
def folder_display(settings):
    """Folder declares its key as its only display field; display rows fall back."""
    settings.REBAC_DISPLAY_FIELDS = "fallback"
    display.declare(Folder, "id")
    yield
    display.declare(Folder)


@pytest.fixture
def profile_world(settings):
    settings.REBAC_BOUNDED_WALK = False
    with security_world(PROFILE_SCHEMA):
        with system_context(reason="display prefetch profile fixture"):
            Folder.objects.bulk_create([Folder(pk=10), Folder(pk=11)])
            FolderProfile.objects.bulk_create(
                [
                    FolderProfile(pk=30, folder_id=10, label="first"),
                    FolderProfile(pk=31, folder_id=11, label="second"),
                ]
            )
        write_relationships(
            [
                RelationshipTuple(ObjectRef("spec/folder", str(pk)), "reader", ACTOR)
                for pk in (10, 11)
            ]
            + [
                RelationshipTuple(ObjectRef("spec/folderprofile", str(pk)), "reader", ACTOR)
                for pk in (30, 31)
            ]
        )
        yield


def admission_rows(schema, grants):
    """The admission world's folders and docs under ``schema``, the actor reading ``grants``."""
    with system_context(reason="display prefetch gated fixture"):
        Folder.objects.bulk_create([Folder(pk=20), Folder(pk=21)])
        Folder.objects.bulk_create([Folder(pk=pk, parent_id=20) for pk in (10, 11, 12)])
        Doc.objects.bulk_create([Doc(pk=pk, folder_id=f) for pk, f in ((2, 10), (4, 11), (5, 12))])
    write_relationships(
        [RelationshipTuple(ObjectRef("spec/folder", str(pk)), "reader", ACTOR) for pk in grants]
    )


@pytest.mark.parametrize("showing", ["fallback", True, False])
@pytest.mark.usefixtures("admission_world")
def test_an_explicit_prefetch_level_delivers_display_rows(settings, showing):
    settings.REBAC_DISPLAY_FIELDS = showing
    display.declare(Folder, "id")
    unread(12)
    try:
        with evaluator_scope():
            docs = prefetched_folders(Folder.objects.with_actor(ACTOR))
            # The caller's own filter on the key still decides which targets exist.
            (narrowed,) = prefetched_folders(
                Folder.objects.with_actor(ACTOR).filter(pk=10), ids=(5,)
            )
        assert narrowed.folder is None
        if not showing:
            assert [row.folder and row.folder.pk for row in docs] == [10, 11, None]
            assert not any(row.folder and display.is_display_row(row.folder) for row in docs)
            return
        assert [row.folder.pk for row in docs] == [10, 11, 12]
        shown = [display.is_display_row(row.folder) for row in docs]
        assert shown == ([False, False, True] if showing == "fallback" else [True, True, True])
        for row in docs:
            assert row.folder.actor() == ACTOR
            if display.is_display_row(row.folder):
                # Only the declared fields: the parent key is hidden, and no bypass travels on.
                assert row.folder.parent_id is None
                assert "parent" in redacted_fields(row.folder)
                assert not getattr(row.folder, "_rebac_loaded_bypassed", False)
                assert row.folder.parent is None
            else:
                assert row.folder.parent_id == 20
    finally:
        display.declare(Folder)


@pytest.mark.contract("ENF.display-fields-off")
@pytest.mark.usefixtures("admission_world")
def test_an_explicit_prefetch_level_of_a_model_without_display_fields_is_unchanged(settings):
    settings.REBAC_DISPLAY_FIELDS = "fallback"
    unread(12)
    with evaluator_scope():
        docs = prefetched_folders(Folder.objects.with_actor(ACTOR).filter(parent_id=20))
    assert [row.folder and row.folder.pk for row in docs] == [10, 11, None]


@pytest.mark.usefixtures("admission_world")
def test_an_explicit_prefetch_level_with_no_missing_target_reads_nothing_more(settings):
    display.declare(Folder, "id")
    try:
        counts = []
        for showing in (False, "fallback"):
            settings.REBAC_DISPLAY_FIELDS = showing
            with evaluator_scope(), CaptureQueriesContext(connection) as queries:
                docs = prefetched_folders(Folder.objects.with_actor(ACTOR))
            assert [(row.folder.pk, display.is_display_row(row.folder)) for row in docs] == [
                (10, False),
                (11, False),
                (12, False),
            ]
            counts.append(len(queries))
        assert counts[0] == counts[1]
    finally:
        display.declare(Folder)


@pytest.mark.usefixtures("admission_world")
def test_a_display_row_carries_no_caller_annotation_joined_row_or_projection(folder_display):
    unread(12)
    unread(20)
    display.declare(Folder, "id", "parent")
    with evaluator_scope():
        annotated = prefetched_folders(Folder.objects.with_actor(ACTOR).annotate(up=F("parent_id")))
        joined = prefetched_folders(Folder.objects.with_actor(ACTOR).select_related("parent"))
        projected = prefetched_folders(Folder.objects.with_actor(ACTOR).only("id"))
    assert annotated[0].folder.up == 20
    shown = annotated[2].folder
    assert display.is_display_row(shown) and not hasattr(shown, "up")
    shown = joined[2].folder
    # The declared parent key shows; the caller's joined parent row is not carried with it.
    assert display.is_display_row(shown) and shown.parent_id == 20
    assert "parent" not in shown._state.fields_cache
    assert not getattr(shown, "_rebac_loaded_bypassed", False)
    shown = projected[2].folder
    assert display.is_display_row(shown) and shown.parent_id == 20


@pytest.mark.parametrize("showing", ["fallback", True])
@pytest.mark.usefixtures("admission_world")
def test_a_display_level_refuses_a_filter_on_a_column_its_display_rows_hide(settings, showing):
    settings.REBAC_DISPLAY_FIELDS = showing
    display.declare(Folder, "id")
    unread(12)
    try:
        for folders in (
            Folder.objects.with_actor(ACTOR).filter(parent_id=20),
            Folder.objects.with_actor(ACTOR).filter(parent__parent__isnull=True),
            Folder.objects.with_actor(ACTOR).exclude(parent_id=21).distinct(),
        ):
            with evaluator_scope(), pytest.raises(PermissionDenied, match="display rows"):
                prefetched_folders(folders, ids=(5,))
        # The key and the declared display fields are allowed, and so is ordering.
        with evaluator_scope():
            (allowed,) = prefetched_folders(
                Folder.objects.with_actor(ACTOR).filter(pk__in=(11, 12)).order_by("-parent_id"),
                ids=(5,),
            )
        assert allowed.folder.pk == 12 and display.is_display_row(allowed.folder)
    finally:
        display.declare(Folder)
    settings.REBAC_DISPLAY_FIELDS = False
    with evaluator_scope():
        (off,) = prefetched_folders(Folder.objects.with_actor(ACTOR).filter(parent_id=20), ids=(5,))
    assert off.folder is None


@pytest.mark.parametrize("showing", ["fallback", True])
@pytest.mark.usefixtures("admission_world")
def test_a_display_level_refuses_a_subquery_not_read_as_its_actor(settings, showing):
    settings.REBAC_DISPLAY_FIELDS = showing
    display.declare(Folder, "id")
    unread(12)
    folders = Folder.objects.with_actor(ACTOR)
    docs = Doc.objects.with_actor(ACTOR)
    try:
        refused = (
            lambda parent: folders.filter(pk__in=folders_under(parent)),
            # A subquery read as the actor, or under its own bypass, does not vouch for
            # the ones in what decides its rows: they decide the keys it returns or
            # correlates.
            lambda parent: folders.filter(
                pk__in=docs.filter(folder_id__in=folders_under(parent)).values("folder_id")
            ),
            lambda parent: folders.filter(
                Exists(docs.filter(folder=OuterRef("pk"), folder_id__in=folders_under(parent)))
            ),
            lambda parent: folders.filter(
                pk__in=Folder.objects.system_context(reason="spec.display.subquery")
                .filter(pk__in=folders_under(parent))
                .values("pk")
            ),
        )
        for level in refused:
            for parent in (20, 21):
                with (
                    evaluator_scope(),
                    pytest.raises(PermissionDenied, match="not read as its actor"),
                ):
                    prefetched_folders(level(parent), ids=(5,))
        # The library wraps a plain Prefetch queryset into a subquery of the actor's scope.
        for parent in (20, 21):
            with (
                evaluator_scope(),
                pytest.raises(PermissionDenied, match=r"RebacQuerySet \(Model\.objects\), not a"),
            ):
                list(
                    Doc.objects.filter(pk=5)
                    .with_actor(ACTOR)
                    .rebac_prefetch_related(
                        Prefetch("folder", queryset=Folder._base_manager.filter(parent_id=parent))
                    )
                )
        # A subquery is judged by the decision the statement compiles: one built under
        # the actor and read in a system_context() block reads as the block.
        with actor_context(ACTOR):
            built = [
                folders.filter(pk__in=Folder.objects.filter(parent_id=parent).values("pk"))
                for parent in (20, 21)
            ]
        for level in built:
            with (
                system_context(reason="spec.display.block"),
                evaluator_scope(),
                pytest.raises(PermissionDenied, match="not read as its actor"),
            ):
                prefetched_folders(level, ids=(5,))
        settings.REBAC_STRICT_MODE = False
        for parent in (20, 21):
            with evaluator_scope(), pytest.raises(PermissionDenied, match="not read as its actor"):
                prefetched_folders(
                    folders.filter(pk__in=Folder.objects.filter(parent_id=parent).values("pk")),
                    ids=(5,),
                )
        settings.REBAC_STRICT_MODE = True
        # A subquery read as the same actor, or under its own public bypass, is allowed,
        # with the statement part Django builds for it (an exclude() across a relation).
        with evaluator_scope():
            (scoped,) = prefetched_folders(
                folders.filter(
                    pk__in=Folder.objects.with_actor(ACTOR).filter(parent_id=20).values("pk")
                ),
                ids=(5,),
            )
            (pinned,) = prefetched_folders(
                folders.filter(
                    pk__in=Folder.objects.system_context(reason="spec.display.subquery")
                    .filter(pk=12)
                    .exclude(doc__label="spec.display.none")
                    .values("pk")
                ),
                ids=(5,),
            )
        assert scoped.folder is None
        assert pinned.folder.pk == 12 and display.is_display_row(pinned.folder)
    finally:
        display.declare(Folder)


@pytest.mark.parametrize("showing", ["fallback", True])
@pytest.mark.usefixtures("admission_world")
def test_a_display_level_refuses_a_sliced_boolean_combination(settings, showing):
    settings.REBAC_DISPLAY_FIELDS = showing
    display.declare(Folder, "id")
    unread(12)
    folders = Folder.objects.with_actor(ACTOR)
    try:
        # Django selects a sliced operand of | or ^ by a subquery that only the level's
        # own scope covers, and the capture drops it: the operand's filter, ordering and
        # slice choose rows.
        levels = [
            *(
                folders.filter(pk=-1) | folders.filter(parent_id=parent).order_by("pk")[:5]
                for parent in (20, 21)
            ),
            *(
                folders.filter(parent_id=parent).order_by("pk")[:5] | folders.filter(pk=-1)
                for parent in (20, 21)
            ),
            *(
                folders.filter(pk=-1) ^ folders.filter(parent_id=parent).order_by("pk")[:5]
                for parent in (20, 21)
            ),
            # Here only the ordering decides which row the slice keeps.
            *(
                folders.filter(pk=-1) | folders.filter(pk__in=(12, 21)).order_by(order)[:1]
                for order in ("parent_id", "-parent_id")
            ),
        ]
        for level in levels:
            with (
                evaluator_scope(),
                pytest.raises(PermissionDenied, match="combines a sliced queryset"),
            ):
                prefetched_folders(level, ids=(5,))
        # An unsliced combination is one set of conditions, checked as the level's own,
        # and a sliced one in a subquery read as the actor is that subquery's.
        with evaluator_scope():
            (either,) = prefetched_folders(folders.filter(pk=10) | folders.filter(pk=12), ids=(5,))
            (both,) = prefetched_folders(
                folders.filter(pk__in=(10, 12)) & folders.filter(pk__gt=0), ids=(5,)
            )
            (nested,) = prefetched_folders(
                folders.filter(
                    pk__in=(
                        folders.filter(pk=-1) | folders.filter(parent_id=20).order_by("pk")[:5]
                    ).values("pk")
                ),
                ids=(5,),
            )
        for doc in (either, both):
            assert doc.folder.pk == 12 and display.is_display_row(doc.folder)
        assert nested.folder is None
        with evaluator_scope(), pytest.raises(PermissionDenied, match=r"on Folder\.parent"):
            prefetched_folders(folders.filter(pk=-1) | folders.filter(parent_id=20), ids=(5,))
    finally:
        display.declare(Folder)


@pytest.mark.parametrize("showing", ["fallback", True])
@pytest.mark.usefixtures("admission_world")
def test_a_display_level_inspects_only_the_subqueries_that_decide_its_rows(settings, showing):
    settings.REBAC_DISPLAY_FIELDS = showing
    display.declare(Folder, "id")
    unread(12)
    folders = Folder.objects.with_actor(ACTOR)
    parent = Subquery(Folder._base_manager.filter(pk=OuterRef("pk")).values("parent_id")[:1])
    try:
        # What a level selects, or orders by, decides none of its rows.
        with evaluator_scope():
            (annotated,) = prefetched_folders(folders.annotate(seen=parent), ids=(5,))
            (ordered,) = prefetched_folders(folders.order_by(parent), ids=(5,))
        for doc in (annotated, ordered):
            assert doc.folder.pk == 12 and display.is_display_row(doc.folder)
        assert not hasattr(annotated.folder, "seen")
        # A filter on such a value decides them.
        for level in (
            folders.annotate(seen=parent).filter(seen=20),
            folders.alias(seen=parent).filter(seen=20),
        ):
            with evaluator_scope(), pytest.raises(PermissionDenied, match="not read as its actor"):
                prefetched_folders(level, ids=(5,))
    finally:
        display.declare(Folder)


@pytest.mark.parametrize("showing", [False, "fallback", True])
def test_field_read_gates_refuse_a_display_level_filter_in_every_mode(settings, showing):
    settings.REBAC_BOUNDED_WALK = False
    settings.REBAC_FIELD_READ_MODE = "redact"
    settings.REBAC_DISPLAY_FIELDS = showing
    with security_world(GATED_PARENT_SCHEMA):
        admission_rows(GATED_PARENT_SCHEMA, grants=(10, 11, 20))
        display.declare(Folder, "id")
        try:
            for parent in (20, 21):
                with evaluator_scope(), pytest.raises(PermissionDenied, match="read__parent"):
                    prefetched_folders(
                        Folder.objects.with_actor(ACTOR).filter(parent_id=parent), ids=(5,)
                    )
        finally:
            display.declare(Folder)


@pytest.mark.parametrize("form", ["list", "iterator"])
@pytest.mark.parametrize("mode", ["redact", "omit"])
def test_a_key_its_gate_withdraws_ends_with_no_target_and_no_display_row(settings, form, mode):
    settings.REBAC_BOUNDED_WALK = False
    settings.REBAC_FIELD_READ_MODE = mode
    with security_world(GATED_FOLDER_SCHEMA):
        admission_rows(GATED_FOLDER_SCHEMA, grants=(10, 11))
        display.declare(Folder, "id")
        try:
            for showing in (False, "fallback", True):
                settings.REBAC_DISPLAY_FIELDS = showing
                for to_attr in (None, "shown"):
                    with evaluator_scope():
                        rows = Doc.objects.filter(pk__in=(2, 4, 5)).order_by("pk").with_actor(ACTOR)
                        rows = rows.prefetch_related(
                            Prefetch(
                                "folder",
                                queryset=Folder.objects.with_actor(ACTOR),
                                **({"to_attr": to_attr} if to_attr else {}),
                            )
                        )
                        docs = (
                            list(rows.iterator(chunk_size=10)) if form == "iterator" else list(rows)
                        )
                    # Every instance's key is withdrawn: it ends holding no target and no display row.
                    for row in docs:
                        assert "folder_id" not in vars(row) or row.folder_id is None
                        held = (
                            getattr(row, to_attr)
                            if to_attr
                            else row._state.fields_cache.get("folder")
                        )
                        assert held is None, (showing, to_attr, held)
        finally:
            display.declare(Folder)


def test_a_forward_one_to_one_display_row_keeps_the_reverse_cache(profile_world, settings):
    display.declare(Folder, "id")
    try:
        counts = []
        for showing in (False, "fallback"):
            settings.REBAC_DISPLAY_FIELDS = showing
            with evaluator_scope(), CaptureQueriesContext(connection) as queries:
                rows = list(
                    FolderProfile.objects.filter(pk__in=(30, 31))
                    .order_by("pk")
                    .with_actor(ACTOR)
                    .prefetch_related(Prefetch("folder", queryset=Folder.objects.with_actor(ACTOR)))
                )
            assert [row.folder.pk for row in rows] == [10, 11]
            counts.append(len(queries))
        # Django already read the level; it is not read again.
        assert counts[0] == counts[1]
        unread(11)
        with evaluator_scope():
            rows = list(
                FolderProfile.objects.filter(pk__in=(30, 31))
                .order_by("pk")
                .with_actor(ACTOR)
                .prefetch_related(Prefetch("folder", queryset=Folder.objects.with_actor(ACTOR)))
            )
        shown = rows[1].folder
        assert display.is_display_row(shown) and not display.is_display_row(rows[0].folder)
        assert FolderProfile.folder.field.remote_field.get_cached_value(shown) is rows[1]
    finally:
        display.declare(Folder)


@pytest.mark.parametrize("showing", ["fallback", True])
def test_a_reverse_one_to_one_level_is_matched_with_to_attr(profile_world, settings, showing):
    settings.REBAC_DISPLAY_FIELDS = showing
    display.declare(FolderProfile, "id", "label")
    unread(31, "spec/folderprofile")
    try:
        with evaluator_scope():
            folders = list(
                Folder.objects.filter(pk__in=(10, 11))
                .order_by("pk")
                .with_actor(ACTOR)
                .prefetch_related(
                    Prefetch(
                        "profile", queryset=FolderProfile.objects.with_actor(ACTOR), to_attr="shown"
                    )
                )
            )
    finally:
        display.declare(FolderProfile)
    assert [(row.shown.pk, row.shown.label) for row in folders] == [(30, "first"), (31, "second")]
    assert [display.is_display_row(row.shown) for row in folders] == (
        [False, True] if showing == "fallback" else [True, True]
    )
    # The display row's own key stays hidden.
    assert folders[1].shown.folder_id is None


def test_a_to_field_level_is_matched(settings):
    settings.REBAC_BOUNDED_WALK = False
    settings.REBAC_DISPLAY_FIELDS = "fallback"
    with security_world(CODED_SCHEMA):
        with system_context(reason="display prefetch to_field fixture"):
            CodedFolder.objects.create(pk=1, code="top")
            CodedFolder.objects.create(pk=2, code="kid", parent_id="top")
        write_relationships(
            [RelationshipTuple(ObjectRef("spec/codedfolder", "2"), "reader", ACTOR)]
        )
        display.declare(CodedFolder, "id")
        try:
            with evaluator_scope():
                (kid,) = list(
                    CodedFolder.objects.filter(pk=2)
                    .with_actor(ACTOR)
                    .prefetch_related(
                        Prefetch("parent", queryset=CodedFolder.objects.with_actor(ACTOR))
                    )
                )
        finally:
            display.declare(CodedFolder)
    parent = CodedFolder.parent.field.get_cached_value(kid)
    assert parent.pk == 1 and display.is_display_row(parent) and parent.code is None


@pytest.mark.usefixtures("admission_world")
def test_omit_mode_matches_and_omits(folder_display, settings):
    settings.REBAC_FIELD_READ_MODE = "omit"
    unread(12)
    with evaluator_scope():
        docs = prefetched_folders(Folder.objects.with_actor(ACTOR))
    shown = docs[2].folder
    assert shown.pk == 12 and display.is_display_row(shown)
    assert "parent" in omitted_fields(shown)


@pytest.mark.usefixtures("admission_world")
def test_rebac_prefetch_related_yields_display_rows(folder_display):
    unread(12)
    with evaluator_scope():
        docs = list(
            Doc.objects.filter(pk__in=(2, 4, 5))
            .order_by("pk")
            .with_actor(ACTOR)
            .rebac_prefetch_related("folder")
        )
    assert [(row.folder.pk, display.is_display_row(row.folder)) for row in docs] == [
        (10, False),
        (11, False),
        (12, True),
    ]


@pytest.mark.parametrize("form", ["prefixed", "nested", "iterator"])
@pytest.mark.usefixtures("admission_world")
def test_prefixed_nested_and_iterated_levels_deliver_display_rows(folder_display, form):
    unread(12)
    folders = Folder.objects.with_actor(ACTOR)
    with evaluator_scope():
        if form == "iterator":
            rows = Doc.objects.filter(pk__in=(2, 4, 5)).order_by("pk").with_actor(ACTOR)
            docs = list(
                rows.prefetch_related(Prefetch("folder", queryset=folders)).iterator(chunk_size=2)
            )
        else:
            if form == "nested":
                lookups = (
                    Prefetch(
                        "doc_set",
                        queryset=Doc.objects.with_actor(ACTOR)
                        .order_by("pk")
                        .prefetch_related(Prefetch("folder", queryset=folders)),
                    ),
                )
            else:
                lookups = (
                    Prefetch("doc_set", queryset=Doc.objects.with_actor(ACTOR).order_by("pk")),
                    Prefetch("doc_set__folder", queryset=folders),
                )
            (root,) = list(Doc.objects.filter(pk=1).with_actor(ACTOR).prefetch_related(*lookups))
            docs = list(root.doc_set.all())
    got = {(row.pk, row.folder.pk, display.is_display_row(row.folder)) for row in docs}
    assert (5, 12, True) in got and (2, 10, False) in got


@pytest.mark.usefixtures("admission_world")
def test_a_generic_prefetch_level_is_left_as_it_is(folder_display):
    unread(12)
    folder_type = ContentType.objects.get_for_model(Folder)
    with system_context(reason="display prefetch generic fixture"):
        Doc.objects.filter(pk=5).update(content_type=folder_type, object_id=12)
    with evaluator_scope():
        (doc,) = list(
            Doc.objects.filter(pk=5)
            .with_actor(ACTOR)
            .prefetch_related(GenericPrefetch("generic_parent", [Folder.objects.with_actor(ACTOR)]))
        )
    assert doc.generic_parent is None
