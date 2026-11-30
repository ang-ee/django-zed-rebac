"""A row's write gates are decided on the database the write goes to.

A queryset write was decided on the queryset's database. An instance was not:
its save and delete gates, their field gates, the gate on the rows a
many-to-many change reaches, the parents a new row is created under, and
``instance.check_access()`` all asked where the relationship model's reads are
routed, whatever database the instance was read from and written to. Where
two databases hold different grants, a writer of a row on one saved and
deleted the row of the same id on the other.

Here two databases hold the same rows and opposite grants, and every instance
write is decided for the database it runs on, in both directions.
"""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.db import connections
from django.db.models import F
from django.test.utils import CaptureQueriesContext

from rebac import PermissionDenied, SubjectRef, actor_context, sudo
from rebac.backends import reset_backend
from rebac.backends.auth import RebacBackend
from rebac.decorators import check_permission, require_permission
from rebac.drf import RebacPermission
from rebac.field_visibility import redacted_fields
from rebac.models import Relationship
from rebac.models.generation import SchemaGeneration
from rebac.resources import row_alias
from rebac.testing import install_schema
from tests.backend_setup import sqlite_alias
from tests.testapp.models import Folder, Post

pytestmark = pytest.mark.django_db

WRITER = SubjectRef.of("auth/user", "writer")
OTHER = "write_alias_other"
PAIRS = [("default", OTHER), (OTHER, "default")]
SCHEMA = """
definition auth/user {}
definition blog/folder {
    relation owner: auth/user
    relation items: blog/post // rebac:field=collected_posts
    permission read = owner + items->read
    permission write = owner
}
definition blog/post {
    relation owner: auth/user
    relation editor: auth/user
    relation viewer: auth/user
    relation folder: blog/folder // rebac:field=folder
    permission read = owner + editor + viewer
    permission write = owner + editor
    permission write__title = owner
    permission read__body = owner
    permission delete = owner
    permission create = folder->write
}
"""


def _grant(alias: str, type_: str, id_: object, relation: str) -> None:
    Relationship(
        resource_type=type_,
        resource_id=str(id_),
        relation=relation,
        subject_type=WRITER.subject_type,
        subject_id=WRITER.subject_id,
    ).save(using=alias)


@pytest.fixture
def two(django_db_blocker, tmp_path) -> Iterator[None]:
    """Post 1 and folder 1 on both databases, nothing granted yet."""
    target = sqlite_alias(OTHER, tmp_path / "other.sqlite3")
    connections[OTHER] = target
    try:
        with django_db_blocker.unblock():
            with target.schema_editor() as editor:
                for model in (*apps.get_app_config("rebac").get_models(), Folder, Post):
                    editor.create_model(model)
            SchemaGeneration.objects.using(OTHER).create(pk=1, revision="")
            install_schema(SCHEMA)
            for alias in ("default", OTHER):
                Folder._base_manager.using(alias).bulk_create([Folder(id=1, name="f")])
                Post._base_manager.using(alias).bulk_create([Post(id=1, title="t", body="b")])
            yield
    finally:
        reset_backend()
        target.close()
        del connections[OTHER]


def _stored(alias: str) -> list[tuple[Any, ...]]:
    return list(Post._base_manager.using(alias).order_by("pk").values_list("pk", "title", "body"))


def _loaded(alias: str) -> Post:
    row = Post.objects.using(alias).with_actor(WRITER).get(pk=1)
    assert row._state.db == alias
    return row


def _save(alias: str) -> None:
    row = _loaded(alias)
    row.body = "written"
    row.save()


def _save_fields(alias: str) -> None:
    row = _loaded(alias)
    row.body = "written"
    row.save(update_fields=["body"])


def _save_using(alias: str) -> None:
    """Loaded from the other database, saved to this one."""
    row = _loaded(OTHER if alias == "default" else "default")
    row.body = "written"
    row.save(using=alias)


def _delete(alias: str) -> None:
    _loaded(alias).delete()


def _queryset_update(alias: str) -> None:
    assert Post.objects.using(alias).with_actor(WRITER).filter(pk=1).update(body="written") == 1


WRITES = [_save, _save_fields, _save_using, _delete, _queryset_update]
BEFORE = [(1, "t", "b")]


@pytest.mark.parametrize("write", WRITES, ids=lambda write: write.__name__)
@pytest.mark.parametrize(("holds_on", "views_on"), PAIRS)
def test_a_row_is_written_where_the_writer_holds_it(two, write, holds_on, views_on):
    """The writer owns the post on one database and only views it on the other."""
    _grant(holds_on, "blog/post", 1, "owner")
    _grant(views_on, "blog/post", 1, "viewer")
    with pytest.raises(PermissionDenied):
        write(views_on)
    assert _stored(views_on) == BEFORE
    assert _stored(holds_on) == BEFORE
    write(holds_on)
    assert _stored(views_on) == BEFORE
    assert _stored(holds_on) == ([] if write is _delete else [(1, "t", "written")])


@pytest.mark.parametrize(("holds_on", "views_on"), PAIRS)
def test_an_instance_answers_for_the_database_it_was_read_from(two, holds_on, views_on):
    _grant(holds_on, "blog/post", 1, "owner")
    _grant(views_on, "blog/post", 1, "viewer")
    held, viewed = _loaded(holds_on), _loaded(views_on)
    assert [held.has_access(action) for action in ("read", "write", "delete")] == [True] * 3
    assert [viewed.has_access(action) for action in ("read", "write", "delete")] == [
        True,
        False,
        False,
    ]
    assert held.check_access("write").allowed and not viewed.check_access("write").allowed
    assert held.denied_read_fields() == frozenset()
    assert viewed.denied_read_fields() == frozenset({"body"})
    assert redacted_fields(viewed.redacted(mode="redact")) == frozenset({"body"})


@pytest.mark.parametrize(("holds_on", "edits_on"), PAIRS)
def test_a_field_gate_is_asked_where_the_row_is_written(two, holds_on, edits_on):
    """An editor on both databases; the title's gate is the owner's, held on one."""
    for alias in ("default", OTHER):
        _grant(alias, "blog/post", 1, "editor")
    _grant(holds_on, "blog/post", 1, "owner")

    def retitle(alias: str) -> None:
        row = _loaded(alias)
        row.title = "retitled"
        row.save()

    with pytest.raises(PermissionDenied, match="write__title"):
        retitle(edits_on)
    retitle(holds_on)
    assert _stored(edits_on) == BEFORE
    assert _stored(holds_on) == [(1, "retitled", "b")]


@pytest.mark.parametrize("how", ["queryset create", "instance save"])
@pytest.mark.parametrize(("holds_on", "lacks_on"), PAIRS)
def test_a_row_is_created_under_a_parent_held_where_it_is_created(two, how, holds_on, lacks_on):
    """Creating a post needs ``write`` on its folder, owned on one database only."""
    _grant(holds_on, "blog/folder", 1, "owner")

    def create(alias: str) -> None:
        if how == "queryset create":
            Post.objects.using(alias).with_actor(WRITER).create(title="new", folder_id=1)
        else:
            Post(title="new", folder_id=1).with_actor(WRITER).save(using=alias)

    with pytest.raises(PermissionDenied):
        create(lacks_on)
    create(holds_on)
    assert len(_stored(lacks_on)) == 1
    assert len(_stored(holds_on)) == 2


@pytest.mark.parametrize(("holds_on", "lacks_on"), PAIRS)
def test_a_related_row_is_gated_where_the_change_is_written(two, holds_on, lacks_on):
    """Collecting a post in a folder lets its readers read the folder: it needs ``write``
    on the folder, owned on one database only."""
    for alias in ("default", OTHER):
        _grant(alias, "blog/post", 1, "owner")
    _grant(holds_on, "blog/folder", 1, "owner")
    through = Post.collections.through._base_manager

    def collect(alias: str) -> None:
        folder = Folder._base_manager.using(alias).get(pk=1)
        _loaded(alias).collections.add(folder)

    with pytest.raises(PermissionDenied):
        collect(lacks_on)
    assert through.using(lacks_on).count() == 0
    collect(holds_on)
    assert through.using(holds_on).count() == 1
    assert through.using(lacks_on).count() == 0


@pytest.mark.parametrize(("holds_on", "edits_on"), PAIRS)
def test_a_write_expression_reads_a_field_where_the_row_is_written(
    two, settings, holds_on, edits_on
):
    """An editor on both databases; the body is the owner's to read, on one. An expression
    that copies the body into the title would show it where the editor may not read it."""
    settings.REBAC_FIELD_READ_MODE = "redact"
    install_schema(SCHEMA.replace("    permission write__title = owner\n", ""))
    for alias in ("default", OTHER):
        _grant(alias, "blog/post", 1, "editor")
    _grant(holds_on, "blog/post", 1, "owner")

    def copy_body(alias: str) -> None:
        row = _loaded(alias)
        row.title = F("body")
        row.save()

    with pytest.raises(PermissionDenied, match="read__body"):
        copy_body(edits_on)
    copy_body(holds_on)
    assert _stored(edits_on) == BEFORE
    assert _stored(holds_on) == [(1, "b", "b")]


@pytest.mark.parametrize(("loaded_from", "saved_to"), PAIRS)
def test_a_row_saved_to_another_database_asks_its_field_gates_there(two, loaded_from, saved_to):
    """What was loaded says nothing of the row stored on another database: saved there, every
    field the save writes counts as changed, and its gate is asked."""
    Post._base_manager.using(loaded_from).filter(pk=1).update(title="their title")
    for alias in ("default", OTHER):
        _grant(alias, "blog/post", 1, "editor")

    def carry() -> None:
        _loaded(loaded_from).save(using=saved_to)

    with pytest.raises(PermissionDenied, match="write__title"):
        carry()
    assert _stored(saved_to) == BEFORE
    # Named fields are the fields written: the editor's body goes across, the title does not.
    row = _loaded(loaded_from)
    row.body = "carried"
    row.save(using=saved_to, update_fields=["body"])
    assert _stored(saved_to) == [(1, "t", "carried")]
    _grant(saved_to, "blog/post", 1, "owner")
    carry()
    assert _stored(saved_to) == [(1, "their title", "b")]


@pytest.mark.parametrize(("loaded_from", "saved_to"), PAIRS)
def test_a_row_with_a_hidden_field_saved_to_another_database_writes_the_rest(
    two, settings, loaded_from, saved_to
):
    """Loaded with its body hidden, the row writes back what changed; saved to another
    database it writes every field but the hidden one."""
    settings.REBAC_FIELD_READ_MODE = "redact"
    install_schema(SCHEMA.replace("    permission write__title = owner\n", ""))
    Post._base_manager.using(loaded_from).filter(pk=1).update(title="their title")
    for alias in ("default", OTHER):
        _grant(alias, "blog/post", 1, "editor")
    row = _loaded(loaded_from)
    assert redacted_fields(row) == {"body"}
    row.save(using=saved_to)
    assert _stored(saved_to) == [(1, "their title", "b")]


@pytest.mark.parametrize(("holds_on", "views_on"), PAIRS)
def test_what_is_asked_about_a_row_is_asked_on_its_database(two, holds_on, views_on):
    """The entry points that are handed a row answer as the row's own ``check_access()``."""
    user = get_user_model().objects.create_user("writer")
    actor = SubjectRef.of("auth/user", str(user.pk))
    for alias, relation in ((holds_on, "owner"), (views_on, "viewer")):
        Relationship(
            resource_type="blog/post",
            resource_id="1",
            relation=relation,
            subject_type=actor.subject_type,
            subject_id=actor.subject_id,
        ).save(using=alias)

    @require_permission("write", resource_arg="post")
    def edit(post: Post) -> str:
        return "edited"

    request = SimpleNamespace(method="PUT", user=user)
    view = SimpleNamespace(action="update", queryset=Post.objects.all())
    for alias, held in ((holds_on, True), (views_on, False)):
        row = Post.objects.using(alias).with_actor(actor).get(pk=1)
        assert row.has_access("write") is held
        assert check_permission("write", row).allowed is held
        assert check_permission("write", row, actor=actor).allowed is held
        assert RebacBackend().has_perm(user, "testapp.change_post", obj=row) is held
        assert RebacPermission().has_object_permission(request, view, row) is held
        with actor_context(actor):
            if held:
                assert edit(row) == "edited"
            else:
                with pytest.raises(PermissionDenied):
                    edit(row)


class _Replica:
    """A router of a primary and a replica: reads from the other database, writes to the default."""

    def db_for_read(self, model: Any, **hints: Any) -> str:
        return OTHER

    def db_for_write(self, model: Any, **hints: Any) -> str:
        return "default"


@pytest.mark.parametrize("holds_on", ["default", OTHER])
def test_a_row_is_asked_about_reading_where_it_was_read_and_writing_where_it_is_written(
    two, settings, holds_on
):
    """With a router that sends a row's writes to another database than it was read from,
    what the reader sees is decided where the values came from, and what the writer may do
    where the write goes."""
    settings.DATABASE_ROUTERS = [_Replica()]
    views_on = OTHER if holds_on == "default" else "default"
    _grant(holds_on, "blog/post", 1, "owner")
    _grant(views_on, "blog/post", 1, "viewer")
    row = Post.objects.with_actor(WRITER).get(pk=1)
    assert (row._state.db, row_alias(row), row_alias(row, "read")) == (OTHER, "default", OTHER)
    assert row_alias(row, "read__body") == OTHER and row_alias(row, "write__title") == "default"
    owns_where_read, owns_where_written = holds_on == OTHER, holds_on == "default"
    assert row.denied_read_fields() == (frozenset() if owns_where_read else frozenset({"body"}))
    assert row.has_access("write") is owns_where_written
    row.body = "written"
    if owns_where_written:
        row.save()
        assert _stored("default") == [(1, "t", "written")]
    else:
        with pytest.raises(PermissionDenied):
            row.save()
        assert _stored("default") == BEFORE
    assert _stored(OTHER) == BEFORE


def test_a_replicas_row_saved_to_its_primary_is_compared_with_what_was_loaded(two, settings):
    """The same rows and grants on both databases, as a primary and its replica hold them. An
    editor who holds no gate on the title changes the body: the title was not touched, and
    its gate is not asked."""
    settings.DATABASE_ROUTERS = [_Replica()]
    for alias in ("default", OTHER):
        _grant(alias, "blog/post", 1, "editor")
    row = Post.objects.with_actor(WRITER).get(pk=1)
    assert row._state.db == OTHER
    row.body = "edited"
    row.save()
    assert _stored("default") == [(1, "t", "edited")]
    row = Post.objects.with_actor(WRITER).get(pk=1)
    row.title = "retitled"
    with pytest.raises(PermissionDenied, match="write__title"):
        row.save()


def test_a_replicas_row_with_a_hidden_field_writes_back_only_what_changed(two, settings):
    """Nothing changed on a row read from the replica: its save writes nothing over what
    another writer has stored on the primary since."""
    settings.DATABASE_ROUTERS = [_Replica()]
    settings.REBAC_FIELD_READ_MODE = "redact"
    for alias in ("default", OTHER):
        _grant(alias, "blog/post", 1, "editor")
    row = Post.objects.with_actor(WRITER).get(pk=1)
    assert redacted_fields(row) == {"body"}
    Post._base_manager.using("default").filter(pk=1).update(title="theirs")
    row.save()
    assert _stored("default") == [(1, "theirs", "b")]


def test_a_row_no_read_produced_is_asked_about_where_the_backend_routes(two):
    """An instance built by hand is on no database: its question is the type's own (does the
    actor hold the action on any row), asked where the backend routes a point check."""
    assert row_alias(Post(id=1)) is None
    assert row_alias(object()) is None
    _grant(OTHER, "blog/post", 1, "owner")
    assert Post(id=1).with_actor(WRITER).has_access("write") is False
    _grant("default", "blog/post", 1, "owner")
    assert Post(id=1).with_actor(WRITER).has_access("write") is True


@pytest.mark.parametrize("then", ["saved again", "a field read again first"])
@pytest.mark.parametrize(("loaded_from", "saved_to"), PAIRS)
def test_what_was_loaded_does_not_follow_a_row_saved_to_another_database(
    two, loaded_from, saved_to, then
):
    """A save moves the row (``_state.db``) to the database it wrote to. The values it was
    loaded with are still those of the first one: the next save, which writes every field
    there, asks every field's gate. A field read again where the row now is changes
    nothing of that."""
    Post._base_manager.using(loaded_from).filter(pk=1).update(title="their title")
    for alias in ("default", OTHER):
        _grant(alias, "blog/post", 1, "editor")
    row = _loaded(loaded_from)
    row.body = "carried"
    row.save(using=saved_to, update_fields=["body"])
    assert row._state.db == saved_to
    if then == "a field read again first":
        row.refresh_from_db(fields=["folder"])
        assert (row._state.db, row.title) == (saved_to, "their title")
    with pytest.raises(PermissionDenied, match="write__title"):
        row.save()
    assert _stored(saved_to) == [(1, "t", "carried")]


@pytest.mark.parametrize("first", ["save", "named fields", "unscoped"])
def test_what_was_loaded_follows_a_replicas_row_to_its_primary(two, settings, first):
    """A replica's row is its primary's row. Saved once, by any save, it is the primary's
    (``_state.db``), and the next save still compares it with what was loaded: the editor
    holds no gate on the title, did not touch it, and is not asked for it."""
    settings.DATABASE_ROUTERS = [_Replica()]
    for alias in ("default", OTHER):
        _grant(alias, "blog/post", 1, "editor")
    row = Post.objects.with_actor(WRITER).get(pk=1)
    row.body = "edited"
    if first == "save":
        row.save()
    elif first == "named fields":
        row.save(update_fields=["body"])
    else:
        with sudo(reason="test save"):
            row.sudo(reason="test save").save()
    assert (row._state.db, _stored("default")) == ("default", [(1, "t", "edited")])
    row.body = "edited again"
    row.with_actor(WRITER).save()
    assert _stored("default") == [(1, "t", "edited again")]
    row.title = "retitled"
    with pytest.raises(PermissionDenied, match="write__title"):
        row.save()


class _Wandering(_Replica):
    """A read placed for an instance (a refresh, a deferred field) goes to the default
    database, as it goes to another replica where there are several."""

    def db_for_read(self, model: Any, **hints: Any) -> str:
        return "default" if hints.get("instance") is not None else OTHER


def test_what_was_loaded_follows_a_row_the_router_reads_again_elsewhere(two, settings):
    """A refresh the router places reads the same row, from whichever database: the row is
    then that database's (``_state.db``), and still compared with what was loaded."""
    settings.DATABASE_ROUTERS = [_Wandering()]
    for alias in ("default", OTHER):
        _grant(alias, "blog/post", 1, "editor")
    row = Post.objects.with_actor(WRITER).get(pk=1)
    assert row._state.db == OTHER
    row.refresh_from_db()
    assert row._state.db == "default"
    row.body = "edited"
    row.save()
    assert _stored("default") == [(1, "t", "edited")]
    row.title = "retitled"
    with pytest.raises(PermissionDenied, match="write__title"):
        row.save()


@pytest.mark.parametrize("through", ["base manager", "scoped manager"])
def test_what_was_loaded_does_not_follow_a_refresh_through_a_queryset_elsewhere(two, through):
    """A queryset the caller passes names no database and is given no hint of the instance:
    with no router it reads the default one. Refreshed in part through it, a row of the
    other database is the default one's, and what it was loaded with does not describe it."""
    Post._base_manager.using(OTHER).filter(pk=1).update(title="their title")
    for alias in ("default", OTHER):
        _grant(alias, "blog/post", 1, "editor")
    row = _loaded(OTHER)
    rows = (
        Post._base_manager.all()
        if through == "base manager"
        else Post.objects.with_actor(WRITER).select_for_update()
    )
    row.refresh_from_db(fields=["folder"], from_queryset=rows)
    assert (row._state.db, row.title) == ("default", "their title")
    with pytest.raises(PermissionDenied, match="write__title"):
        row.save()
    assert _stored("default") == BEFORE


@pytest.mark.parametrize("through", ["named", "queryset for update"])
def test_a_replicas_row_refreshed_from_its_primary_is_the_same_row(two, settings, through):
    """Reading one's own writes: a replica's row refreshed from the primary, by name or
    through a locking queryset. The primary holds the row's own data: the refresh is the
    one statement, it is not decided again, and the row is still compared with what was
    loaded."""
    settings.DATABASE_ROUTERS = [_Replica()]
    for alias in ("default", OTHER):
        _grant(alias, "blog/post", 1, "editor")
    row = Post.objects.with_actor(WRITER).get(pk=1)
    assert row._state.db == OTHER
    with (
        CaptureQueriesContext(connections["default"]) as primary,
        CaptureQueriesContext(connections[OTHER]) as replica,
    ):
        if through == "named":
            row.refresh_from_db(using="default", fields=["folder"])
        else:
            row.refresh_from_db(
                fields=["folder"], from_queryset=Post._base_manager.select_for_update()
            )
    assert (len(primary), len(replica), row._state.db) == (1, 0, "default")
    row.folder = None
    row.save()
    assert list(Post._base_manager.using("default").values_list("title", "folder")) == [("t", None)]


class _Turning:
    """A router that picks a database for each read of the relationship model, in turn."""

    def __init__(self) -> None:
        self.turn = 0

    def db_for_read(self, model: Any, **hints: Any) -> str | None:
        if model is not Relationship:
            return None
        self.turn += 1
        return ("default", OTHER)[self.turn % 2]


@pytest.mark.parametrize(("holds_on", "lacks_on"), PAIRS)
def test_a_row_is_asked_about_on_its_database_whatever_the_router_picks_next(
    two, settings, holds_on, lacks_on
):
    """The question about a row names the row's database. A router that picks one for each
    call is not asked again once it has been compared with."""
    settings.DATABASE_ROUTERS = [_Turning()]
    _grant(holds_on, "blog/post", 1, "owner")
    with sudo(reason="test read"):
        held = Post.objects.using(holds_on).get(pk=1)
        lacked = Post.objects.using(lacks_on).get(pk=1)
    answers = [
        (
            held.with_actor(WRITER).has_access("read"),
            lacked.with_actor(WRITER).has_access("read"),
            held.with_actor(WRITER).check_access("write").allowed,
            lacked.with_actor(WRITER).check_access("write").allowed,
        )
        for _turn in range(5)
    ]
    assert answers == [(True, False, True, False)] * 5


def test_a_lazily_wrapped_row_is_asked_about_as_the_row_it_wraps(two):
    """``request.user`` is one: a model instance to ``isinstance``, its own class to ``type``."""
    from django.utils.functional import SimpleLazyObject

    user = get_user_model().objects.create_user("writer")
    actor = SubjectRef.of("auth/user", str(user.pk))
    Relationship(
        resource_type="blog/post",
        resource_id="1",
        relation="editor",
        subject_type=actor.subject_type,
        subject_id=actor.subject_id,
    ).save(using=OTHER)
    with sudo(reason="test read"):
        row = Post.objects.using(OTHER).get(pk=1)
    wrapped = SimpleLazyObject(lambda: row)
    assert (row_alias(wrapped), row_alias(wrapped, "read")) == (OTHER, OTHER)
    request = SimpleNamespace(method="PUT", user=user)
    view = SimpleNamespace(action="update", queryset=Post.objects.all())
    assert check_permission("write", wrapped, actor=actor).allowed
    assert not check_permission("delete", wrapped, actor=actor).allowed
    assert RebacBackend().has_perm(user, "testapp.change_post", obj=wrapped)
    assert RebacPermission().has_object_permission(request, view, wrapped)


def test_the_fields_of_a_refresh_can_be_given_as_an_iterator(two):
    """Django reads the names, then the library does: the field the refresh loaded is
    compared with what it loaded, and its gate is not asked for an edit of another."""
    for alias in ("default", OTHER):
        _grant(alias, "blog/post", 1, "editor")
    row = _loaded("default")
    row.refresh_from_db(using=OTHER, fields=iter(["title"]))
    row.body = "edited"
    row.save()
    assert _stored(OTHER) == [(1, "t", "edited")]


@pytest.mark.parametrize("scoped", [False, True], ids=["no evaluator", "evaluator scope"])
@pytest.mark.parametrize(("holds_on", "edits_on"), PAIRS)
def test_a_field_of_a_row_is_asked_about_on_its_database_whatever_the_router_picks_next(
    two, settings, holds_on, edits_on, scoped
):
    """As for the row itself: a field check that has compared its database with the routed
    one is decided there, and an answer kept for the request is kept under that database."""
    from rebac import ObjectRef, backend, evaluator_scope
    from rebac.field_visibility import check_field_access

    settings.REBAC_FIELD_READ_MODE = "redact"
    install_schema(SCHEMA.replace("    permission write__title = owner\n", ""))
    for alias in ("default", OTHER):
        _grant(alias, "blog/post", 1, "editor")
    _grant(holds_on, "blog/post", 1, "owner")
    settings.DATABASE_ROUTERS = [_Turning()]

    def asked() -> list[tuple[bool, bool]]:
        return [
            tuple(
                check_field_access(
                    backend(),
                    subject=WRITER,
                    action="read__body",
                    resource=ObjectRef("blog/post", "1"),
                    using=alias,
                ).allowed
                for alias in (holds_on, edits_on)
            )
            for _turn in range(5)
        ]

    def copied() -> list[str]:
        outcomes = []
        for _turn in range(4):
            with sudo(reason="test read"):
                row = Post.objects.using(edits_on).get(pk=1)
            row.title = F("body")
            try:
                row.with_actor(WRITER).save()
            except PermissionDenied:
                outcomes.append("denied")
            else:
                outcomes.append("saved")
        return outcomes

    if scoped:
        with evaluator_scope():
            answers, saves = asked(), copied()
    else:
        answers, saves = asked(), copied()
    assert answers == [(True, False)] * 5
    assert saves == ["denied"] * 4
    assert _stored(edits_on) == BEFORE
