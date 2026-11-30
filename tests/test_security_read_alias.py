"""What a reader may see of a row is decided on the database the row was read from.

A queryset's statement is scoped on the database it reads (0.38.0). Two
decisions taken after the rows are fetched were not: which gated fields of a
row the reader sees (``read__<field>``), and whether the reader holds the rows
a ``rebac_select_related()`` joined. Both asked on the model's read alias from
the router, whatever database the queryset was routed to. Where two databases
hold different grants, a reader saw on one a field they hold only on the
other, and a joined row they may read only on the other.

Here two databases hold the same rows and opposite grants, and every read is
decided for the database it ran on, in both directions.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from asgiref.sync import async_to_sync
from django.apps import apps
from django.db import connections, transaction
from django.test.utils import CaptureQueriesContext

from rebac import PermissionDenied, SubjectRef, evaluator_scope, sudo
from rebac.backends import reset_backend
from rebac.field_visibility import redacted_fields
from rebac.models import Relationship
from rebac.models.generation import SchemaGeneration
from rebac.testing import install_schema
from tests.backend_setup import sqlite_alias
from tests.testapp.models import Folder, Post, SluggedPost

pytestmark = pytest.mark.django_db

READER = SubjectRef.of("auth/user", "reader")
OTHER = "read_alias_other"
SCHEMA = """
caveat link_not_expired(expires_at timestamp, now timestamp) {
    now < expires_at
}
definition auth/user {}
definition blog/folder {
    relation owner: auth/user
    relation viewer: auth/user
    permission read = owner
    permission read__name = owner
}
definition blog/post {
    relation owner: auth/user
    relation viewer: auth/user
    relation maybe: auth/user with link_not_expired
    permission read = owner + viewer
    permission read__body = owner + maybe
}
"""
# The same policy with no caveat declared: the evaluator keeps its field decisions.
PLAIN = "definition auth/user {}" + SCHEMA.split("definition auth/user {}")[1].replace(
    "    relation maybe: auth/user with link_not_expired\n", ""
).replace(" + maybe", "")
assert "caveat" not in PLAIN and "maybe" not in PLAIN


def _grant(alias: str, type_: str, id_: object, relation: str, **caveat: Any) -> None:
    """A relationship row of the reader's, stored on ``alias``."""
    Relationship(
        resource_type=type_,
        resource_id=str(id_),
        relation=relation,
        subject_type=READER.subject_type,
        subject_id=READER.subject_id,
        **caveat,
    ).save(using=alias)


@pytest.fixture
def two(settings, django_db_blocker, tmp_path) -> Iterator[None]:
    """Post 1 in folder 1 on both databases, nothing granted yet."""
    target = sqlite_alias(OTHER, tmp_path / "other.sqlite3")
    connections[OTHER] = target
    try:
        with django_db_blocker.unblock():
            # The tables these reads touch, without the whole migration history.
            with target.schema_editor() as editor:
                for model in (*apps.get_app_config("rebac").get_models(), Folder, Post):
                    editor.create_model(model)
            SchemaGeneration.objects.using(OTHER).create(pk=1, revision="")
            settings.REBAC_FIELD_READ_MODE = "redact"
            install_schema(SCHEMA)
            for alias in ("default", OTHER):
                Folder._base_manager.using(alias).bulk_create([Folder(id=1, name="private")])
                Post._base_manager.using(alias).bulk_create(
                    [Post(id=1, title="t", body="secret", folder_id=1)]
                )
            yield
    finally:
        reset_backend()
        target.close()
        del connections[OTHER]


def _read_list(rows: Any) -> list[Any]:
    return list(rows)


def _read_iterator(rows: Any) -> list[Any]:
    return list(rows.iterator())


def _read_get(rows: Any) -> list[Any]:
    return [rows.get(pk=1)]


def _read_async(rows: Any) -> list[Any]:
    async def read() -> list[Any]:
        return [row async for row in rows]

    return async_to_sync(read)()


READS = [_read_list, _read_iterator, _read_get]
PAIRS = [("default", OTHER), (OTHER, "default")]


@pytest.mark.parametrize("read", READS, ids=lambda read: read.__name__)
@pytest.mark.parametrize("scoped", [False, True], ids=["no evaluator", "evaluator scope"])
@pytest.mark.parametrize(("holds_on", "views_on"), PAIRS)
def test_a_field_is_shown_where_the_reader_holds_it(two, read, scoped, holds_on, views_on):
    """The reader owns the post on one database and only views it on the other."""
    _grant(holds_on, "blog/post", 1, "owner")
    _grant(views_on, "blog/post", 1, "viewer")

    def seen(alias: str) -> tuple[str | None, frozenset[str]]:
        [row] = read(Post.objects.using(alias).with_actor(READER))
        assert row._state.db == alias
        return row.body, redacted_fields(row)

    if scoped:
        with evaluator_scope():
            # Both orders inside one scope: an answer kept for one database
            # must not serve the other.
            answers = {alias: seen(alias) for alias in (views_on, holds_on, views_on)}
    else:
        answers = {alias: seen(alias) for alias in (views_on, holds_on)}
    assert answers[holds_on] == ("secret", frozenset())
    assert answers[views_on] == (None, frozenset({"body"}))


@pytest.mark.parametrize(("holds_on", "views_on"), PAIRS)
def test_a_field_is_shown_where_the_reader_holds_it_async(
    two, holds_on, views_on, transactional_db
):
    _grant(holds_on, "blog/post", 1, "owner")
    _grant(views_on, "blog/post", 1, "viewer")
    for alias, body in ((holds_on, "secret"), (views_on, None)):
        [row] = _read_async(Post.objects.using(alias).with_actor(READER))
        assert (row.body, row._state.db) == (body, alias)


@pytest.mark.parametrize(("holds_on", "views_on"), PAIRS)
def test_a_conditional_grant_is_read_where_the_row_was_read(two, settings, holds_on, views_on):
    """With conditional grants shown, a field is shown where its caveated grant is, not
    where a plain grant on another database would decide the same question."""
    settings.REBAC_FIELD_READ_FAIL_CLOSED_ON_CONDITIONAL = False
    # A viewer on both; on one database a caveated grant of the field, on the
    # other nothing more.
    for alias in ("default", OTHER):
        _grant(alias, "blog/post", 1, "viewer")
    # The caveat's ``now`` is supplied by no read, so the grant stays conditional.
    _grant(
        holds_on,
        "blog/post",
        1,
        "maybe",
        caveat_name="link_not_expired",
        caveat_context={"expires_at": "2999-01-01T00:00:00Z"},
    )
    bodies = {
        alias: [row.body for row in Post.objects.using(alias).with_actor(READER)]
        for alias in ("default", OTHER)
    }
    assert bodies == {holds_on: ["secret"], views_on: [None]}


@pytest.mark.parametrize(("holds_on", "views_on"), PAIRS)
def test_a_plain_grant_elsewhere_does_not_show_a_field_here(two, settings, holds_on, views_on):
    """The same setting, the other way round: the reader owns the post on one database.
    The other one, asked about its own rows, must not be answered by that grant."""
    settings.REBAC_FIELD_READ_FAIL_CLOSED_ON_CONDITIONAL = False
    _grant(holds_on, "blog/post", 1, "owner")
    _grant(views_on, "blog/post", 1, "viewer")
    with evaluator_scope():
        bodies = {
            alias: [row.body for row in Post.objects.using(alias).with_actor(READER)]
            for alias in (views_on, holds_on, views_on)
        }
    assert bodies == {holds_on: ["secret"], views_on: [None]}


@pytest.mark.parametrize("read", READS, ids=lambda read: read.__name__)
@pytest.mark.parametrize(("holds_on", "lacks_on"), PAIRS)
def test_a_joined_row_is_checked_where_it_was_read(two, read, holds_on, lacks_on):
    """The reader reads the post on both databases and its folder on one of them."""
    for alias in ("default", OTHER):
        _grant(alias, "blog/post", 1, "owner")
    _grant(holds_on, "blog/folder", 1, "owner")

    def joined(alias: str) -> list[Any]:
        return read(Post.objects.using(alias).with_actor(READER).rebac_select_related("folder"))

    [row] = joined(holds_on)
    assert (row.folder.name, row.folder._state.db) == ("private", holds_on)
    with pytest.raises(PermissionDenied, match="outside actor scope"):
        joined(lacks_on)


@pytest.mark.parametrize(("holds_on", "views_on"), PAIRS)
def test_a_joined_rows_field_is_shown_where_the_reader_holds_it(two, holds_on, views_on):
    """The folder is readable on both databases; its name is the owner's on one only."""
    install_schema(
        SCHEMA.replace("permission read = owner\n", "permission read = owner + viewer\n")
    )
    for alias in ("default", OTHER):
        _grant(alias, "blog/post", 1, "owner")
    _grant(holds_on, "blog/folder", 1, "owner")
    _grant(views_on, "blog/folder", 1, "viewer")
    names = {}
    for alias in (views_on, holds_on):
        [row] = Post.objects.using(alias).with_actor(READER).rebac_select_related("folder")
        names[alias] = row.folder.name, redacted_fields(row.folder)
    assert names == {
        holds_on: ("private", frozenset()),
        views_on: (None, frozenset({"name"})),
    }


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("alias", ["default", OTHER])
def test_a_grant_rolled_back_on_the_rows_database_is_not_remembered(two, alias):
    """Inside an evaluator scope a field decision is kept for the request, and none is kept
    inside a transaction: the transaction that counts is the one on the database decided on.
    (A policy that declares a caveat keeps no field decision at all, and neither does a
    test that runs inside a transaction of its own; this one does not.)"""
    install_schema(PLAIN)
    _grant(alias, "blog/post", 1, "viewer")

    def body() -> str | None:
        [row] = Post.objects.using(alias).with_actor(READER)
        return row.body

    with evaluator_scope():
        assert body() is None
        with transaction.atomic(using=alias):
            _grant(alias, "blog/post", 1, "owner")
            assert body() == "secret"
            transaction.set_rollback(True, using=alias)
        assert body() is None
        # Committed, it is seen, and then kept.
        _grant(alias, "blog/post", 1, "owner")
        assert body() == "secret"


# The reader holds ``read__body`` on every post of a database where they are a
# member of the administrators' role: a grant that does not depend on the row.
ADMINISTERED = PLAIN.replace(
    "definition blog/post {",
    """definition org/role { relation member: auth/user }
definition blog/post {
    relation admin: org/role // rebac:const=admin""",
).replace("permission read__body = owner", "permission read__body = owner + admin->member")
assert "admin->member" in ADMINISTERED


@pytest.mark.parametrize(("holds_on", "views_on"), PAIRS)
def test_a_hidden_field_is_not_projected_or_filtered_where_it_is_hidden(two, holds_on, views_on):
    """Selecting a gated field as a value, and filtering or ordering by it, need the field on
    every row of the type: asked on the queryset's database, not where the backend routes."""
    install_schema(ADMINISTERED)
    for alias in ("default", OTHER):
        _grant(alias, "blog/post", 1, "viewer")
    _grant(holds_on, "org/role", "admin", "member")

    def rows(alias: str) -> Any:
        return Post.objects.using(alias).with_actor(READER)

    assert list(rows(holds_on).values_list("body", flat=True)) == ["secret"]
    assert list(rows(holds_on).values("body")) == [{"body": "secret"}]
    assert rows(holds_on).filter(body__startswith="sec").count() == 1
    assert [row.pk for row in rows(holds_on).order_by("body")] == [1]
    for read in (
        lambda: list(rows(views_on).values_list("body", flat=True)),
        lambda: list(rows(views_on).values("body")),
        lambda: rows(views_on).filter(body__startswith="sec").count(),
        lambda: list(rows(views_on).order_by("body")),
    ):
        with pytest.raises(PermissionDenied, match="read__body"):
            read()


@pytest.mark.parametrize(("holds_on", "views_on"), PAIRS)
def test_a_refresh_from_another_database_is_decided_there(two, holds_on, views_on):
    """A refresh reads through the unscoped base manager, on the strength of the decision
    that loaded the row. From another database, the row's fields are those hidden there."""
    Post._base_manager.using(views_on).filter(pk=1).update(body="their secret")
    _grant(holds_on, "blog/post", 1, "owner")
    _grant(views_on, "blog/post", 1, "viewer")
    row = Post.objects.using(holds_on).with_actor(READER).get(pk=1)
    assert row.body == "secret"
    row.refresh_from_db(using=views_on)
    assert (row._state.db, row.body, redacted_fields(row)) == (views_on, None, {"body"})
    # The other way a hidden field stays hidden, as on one database.
    row.refresh_from_db(using=holds_on)
    assert (row._state.db, row.body, redacted_fields(row)) == (holds_on, None, {"body"})


@pytest.mark.parametrize(("holds_on", "lacks_on"), PAIRS)
def test_a_refresh_from_a_database_where_the_row_is_not_readable_is_refused(
    two, holds_on, lacks_on
):
    Post._base_manager.using(lacks_on).filter(pk=1).update(title="theirs", body="their secret")
    _grant(holds_on, "blog/post", 1, "owner")
    row = Post.objects.using(holds_on).with_actor(READER).get(pk=1)
    with pytest.raises(PermissionDenied, match="cannot read blog/post:1"):
        row.refresh_from_db(using=lacks_on)
    assert (row._state.db, row.title, row.body) == (holds_on, "t", "secret")
    # Unscoped, a refresh is Django's.
    with sudo(reason="test read"):
        unscoped = Post.objects.using(holds_on).get(pk=1)
    unscoped.refresh_from_db(using=lacks_on)
    assert (unscoped.title, unscoped.body) == ("theirs", "their secret")


@pytest.mark.django_db(transaction=True)
def test_no_decision_is_kept_inside_a_transaction_on_its_own_database(two):
    """The evaluator keeps a decision only outside a transaction: the transaction of the
    database the decision was taken on counts, with those the backend routes to."""
    from rebac import backend
    from rebac.evaluator import _backend_cache_key

    install_schema(PLAIN)
    assert _backend_cache_key(backend(), "blog/post") is not None
    assert _backend_cache_key(backend(), "blog/post", OTHER) is not None
    with transaction.atomic(using=OTHER):
        assert _backend_cache_key(backend(), "blog/post") is not None
        assert _backend_cache_key(backend(), "blog/post", OTHER) is None
    with transaction.atomic():
        assert _backend_cache_key(backend(), "blog/post", OTHER) is None


@pytest.mark.django_db(transaction=True)
def test_a_constant_arm_decided_inside_a_transaction_on_its_database_is_not_kept(two):
    """Whether the reader holds a constant arm is remembered for the request, outside a
    transaction on the database it was decided on."""
    install_schema(
        ADMINISTERED.replace(
            "permission read = owner + viewer", "permission read = owner + viewer + admin->member"
        )
    )
    _grant(OTHER, "org/role", "admin", "member")

    def read() -> list[int]:
        return [row.pk for row in Post.objects.using(OTHER).with_actor(READER)]

    with evaluator_scope() as evaluator:
        assert read() == [1]
        assert [kept is not None for _held, kept in evaluator._constant_witnesses.values()] == [
            True
        ]
        with transaction.atomic(using=OTHER):
            assert read() == [1]
            assert [kept for _held, kept in evaluator._constant_witnesses.values()] == [None]


def test_a_refresh_the_router_places_is_not_decided_again(two, settings):
    """A deferred field's load and a plain ``refresh_from_db()`` read where the router sends
    them: the same data, by the router's contract. Nothing more is asked."""

    class Elsewhere:
        def db_for_read(self, model: Any, **hints: Any) -> str:
            return OTHER

    _grant("default", "blog/post", 1, "owner")
    row = Post.objects.using("default").with_actor(READER).only("title").get(pk=1)
    settings.DATABASE_ROUTERS = [Elsewhere()]
    with CaptureQueriesContext(connections[OTHER]) as queries:
        assert row.body == "secret"
        row.refresh_from_db()
    assert len(queries) == 2
    assert redacted_fields(row) == frozenset()


def test_a_named_refresh_keeps_what_it_loaded_as_the_loaded_values(two):
    """After a refresh from a named database the row is that database's row: saved back
    unchanged it changes nothing there, and no field gate is asked."""
    install_schema(
        PLAIN.replace(
            "permission read__body = owner",
            "permission write = owner + viewer\n    permission write__title = owner",
        )
    )
    Post._base_manager.using(OTHER).filter(pk=1).update(title="their title")
    for alias in ("default", OTHER):
        _grant(alias, "blog/post", 1, "viewer")
    row = Post.objects.using("default").with_actor(READER).get(pk=1)
    row.refresh_from_db(using=OTHER)
    assert (row._state.db, row.title) == (OTHER, "their title")
    row.body = "edited"
    row.save()
    assert list(Post._base_manager.using(OTHER).values_list("title", "body")) == [
        ("their title", "edited")
    ]
    row.title = "retitled"
    with pytest.raises(PermissionDenied, match="write__title"):
        row.save()


def _named_folders(holds_on: str) -> None:
    """Posts and folders the reader views on both databases; a folder's name is the
    administrators', and the reader is one on ``holds_on`` alone."""
    install_schema(
        ADMINISTERED.replace(
            "permission read__name = owner", "permission read__name = owner + admin->member"
        )
        .replace("permission read = owner\n", "permission read = owner + viewer\n")
        .replace(
            "definition blog/folder {",
            "definition blog/folder {\n    relation admin: org/role // rebac:const=admin",
        )
    )
    for alias in ("default", OTHER):
        _grant(alias, "blog/post", 1, "viewer")
        _grant(alias, "blog/folder", 1, "viewer")
    _grant(holds_on, "org/role", "admin", "member")


@pytest.mark.parametrize(("holds_on", "views_on"), PAIRS)
def test_a_nested_querysets_field_gate_is_asked_on_the_statements_database(two, holds_on, views_on):
    """A queryset nested in another names no database of its own: it runs in the statement
    that holds it, and a filter of its own on a gated field is decided where that runs."""
    _named_folders(holds_on)

    def count(alias: str) -> int:
        named = Folder.objects.with_actor(READER).filter(name="private")
        return Post.objects.using(alias).with_actor(READER).filter(folder__in=named).count()

    assert count(holds_on) == 1
    with pytest.raises(PermissionDenied, match="read__name"):
        count(views_on)


@pytest.mark.parametrize(("holds_on", "views_on"), PAIRS)
def test_a_queryset_evaluated_on_another_database_is_checked_again_there(two, holds_on, views_on):
    """One queryset object can be evaluated on several databases. The check its nested
    queryset passed on one says nothing of another."""
    _named_folders(holds_on)
    named = Folder.objects.with_actor(READER).filter(name="private")
    rows = Post.objects.with_actor(READER).filter(folder__in=named)
    assert rows.using(holds_on).count() == 1
    with pytest.raises(PermissionDenied, match="read__name"):
        rows.using(views_on).count()
    assert rows.using(holds_on).count() == 1
    with pytest.raises(PermissionDenied, match="read__name"):
        rows.using(views_on).count()


def test_an_unscoped_refresh_from_a_named_database_makes_its_values_the_loaded_ones(two):
    """A row read under sudo from one database and refreshed in part from another holds
    values of both. Saved under an actor, the fields the refresh did not load count as
    changed, and their gates are asked."""
    install_schema(
        PLAIN.replace(
            "permission read__body = owner",
            "permission write = owner + viewer\n    permission write__title = owner",
        )
    )
    Post._base_manager.using(OTHER).filter(pk=1).update(title="their title")
    _grant("default", "blog/post", 1, "viewer")
    with sudo(reason="test read"):
        row = Post.objects.using(OTHER).get(pk=1)
        row.refresh_from_db(using="default", fields=["body"])
    assert (row._state.db, row.title) == ("default", "their title")
    with pytest.raises(PermissionDenied, match="write__title"):
        row.with_actor(READER).save()
    assert list(Post._base_manager.using("default").values_list("title", flat=True)) == ["t"]


@pytest.mark.parametrize("alias", ["default", OTHER])
def test_the_first_read_of_a_row_built_by_hand_is_decided(two, alias):
    """A refresh reads on the strength of the decision that loaded the row. A row built by
    hand was loaded by none: under an actor its refresh is its first read."""
    _grant(alias, "blog/post", 1, "viewer")
    row = Post(pk=1).with_actor(READER)
    row.refresh_from_db(using=alias)
    assert (row.title, row.body, redacted_fields(row)) == ("t", None, {"body"})
    stranger = Post(pk=1).with_actor(SubjectRef.of("auth/user", "stranger"))
    with pytest.raises(PermissionDenied, match="cannot read blog/post:1"):
        stranger.refresh_from_db(using=alias)
    assert stranger.title == ""
    with sudo(reason="test read"):
        unscoped = Post(pk=1)
        unscoped.refresh_from_db(using=alias)
    assert unscoped.body == "secret"


@pytest.mark.parametrize("scoped", [False, True], ids=["no evaluator", "evaluator scope"])
@pytest.mark.parametrize(("holds_on", "views_on"), PAIRS)
def test_a_nested_queryset_that_names_its_database_is_scoped_there(two, holds_on, views_on, scoped):
    """A nested queryset's scope is built for the database it names. One that names none is
    built for the database its own router gives, which can leave out rows the actor holds on
    the statement's database (never show more): name it."""
    install_schema(
        PLAIN.replace(
            "definition blog/folder {",
            "definition org/role { relation member: auth/user }\ndefinition blog/folder {\n"
            "    relation admin: org/role // rebac:const=admin",
        ).replace("permission read = owner\n", "permission read = owner + admin->member\n")
    )
    for alias in ("default", OTHER):
        _grant(alias, "blog/post", 1, "viewer")
    _grant(holds_on, "org/role", "admin", "member")

    def count(alias: str) -> int:
        readable = Folder.objects.using(alias).with_actor(READER)
        return Post.objects.using(alias).with_actor(READER).filter(folder__in=readable).count()

    if scoped:
        with evaluator_scope():
            assert (count(holds_on), count(views_on)) == (1, 0)
    else:
        assert (count(holds_on), count(views_on)) == (1, 0)


def test_a_partial_refresh_of_a_row_with_a_hidden_field_still_saves_what_changes(two):
    """A row with a hidden field writes back the fields that changed. After a refresh of
    one field from another database the others hold the first one's values: nothing says
    what the second stores, they count as changed, and a later edit is stored."""
    install_schema(
        PLAIN.replace(
            "permission read__body", "permission write = viewer\n    permission read__body"
        )
    )
    for alias in ("default", OTHER):
        _grant(alias, "blog/post", 1, "viewer")
    row = Post.objects.using("default").with_actor(READER).get(pk=1)
    assert redacted_fields(row) == {"body"}
    row.refresh_from_db(using=OTHER, fields=["body"])
    assert (row._state.db, row.body, redacted_fields(row)) == (OTHER, None, {"body"})
    row.title = "retitled"
    row.save()
    assert list(Post._base_manager.using(OTHER).values_list("title", "body")) == [
        ("retitled", "secret")
    ]
    assert list(Post._base_manager.using("default").values_list("title", flat=True)) == ["t"]


def test_a_row_with_no_key_is_not_read(two):
    """Nothing is read for a row with no key, so nothing is decided: Django's error."""
    with pytest.raises(Post.DoesNotExist):
        Post().with_actor(READER).refresh_from_db()


SLUGGED = """
definition auth/user {}
definition blog/sluggedpost {
    relation owner: auth/user
    relation viewer: auth/user
    permission read = owner + viewer
    permission read__title = owner
}
"""


@pytest.fixture
def slugged(two) -> None:
    """A model identified by its slug. Key 1 is ``mine`` on the default database and
    ``theirs`` on the other; key 2 is ``theirs`` on the default database."""
    with connections[OTHER].schema_editor() as editor:
        editor.create_model(SluggedPost)
    install_schema(SLUGGED)
    SluggedPost._base_manager.using("default").bulk_create(
        [
            SluggedPost(id=1, slug="mine", title="my title"),
            SluggedPost(id=2, slug="theirs", title="their title"),
        ]
    )
    SluggedPost._base_manager.using(OTHER).bulk_create(
        [SluggedPost(id=1, slug="theirs", title="their title")]
    )


@pytest.mark.parametrize("built", ["key alone", "key and another row's slug"])
def test_a_row_built_by_hand_is_read_under_the_identity_stored_for_its_key(slugged, built):
    """Django refreshes by primary key. Where a row is identified by another column, the
    question is about the row that key holds, not about the identity the instance was
    built with."""
    _grant("default", "blog/sluggedpost", "mine", "owner")
    theirs = SluggedPost(pk=2) if built == "key alone" else SluggedPost(pk=2, slug="mine")
    with pytest.raises(PermissionDenied, match="cannot read blog/sluggedpost"):
        theirs.with_actor(READER).refresh_from_db()
    assert theirs.title == ""
    mine = SluggedPost(pk=1).with_actor(READER)
    mine.refresh_from_db()
    assert (mine.slug, mine.title, redacted_fields(mine)) == ("mine", "my title", frozenset())
    # A key no row holds is refused as a row the actor may not read is, in the same words.
    refusals = []
    for key in (2, 99):
        with pytest.raises(PermissionDenied) as refusal:
            SluggedPost(pk=key).with_actor(READER).refresh_from_db()
        refusals.append(str(refusal.value))
    assert refusals[0] == refusals[1] and "theirs" not in refusals[0]
    with sudo(reason="test read"):
        unscoped = SluggedPost(pk=2)
        unscoped.refresh_from_db()
    assert unscoped.slug == "theirs"


def test_a_refresh_from_another_database_is_decided_for_the_row_stored_there(slugged):
    """The same key holds another row on the other database: the refresh reads that row,
    and is decided for it, whatever the reader holds there on the row in hand."""
    for alias in ("default", OTHER):
        _grant(alias, "blog/sluggedpost", "mine", "owner")
    row = SluggedPost.objects.using("default").with_actor(READER).get(pk=1)
    with pytest.raises(PermissionDenied, match="cannot read blog/sluggedpost") as refusal:
        row.refresh_from_db(using=OTHER)
    # The refusal names the row as the caller did, not the identity stored under its key.
    assert "theirs" not in str(refusal.value)
    assert (row._state.db, row.slug, row.title) == ("default", "mine", "my title")
    _grant(OTHER, "blog/sluggedpost", "theirs", "viewer")
    row.refresh_from_db(using=OTHER)
    # Read as the row it is there, whose title the reader, an owner of the other, does not hold.
    assert (row._state.db, row.slug, row.title) == (OTHER, "theirs", None)
    assert redacted_fields(row) == {"title"}


def test_a_refresh_of_some_fields_from_another_database_loads_the_identity_too(slugged):
    """Its fields are then hidden, and its later writes asked about, as those of the row
    it has become."""
    for alias in ("default", OTHER):
        _grant(alias, "blog/sluggedpost", "mine", "owner")
    _grant(OTHER, "blog/sluggedpost", "theirs", "viewer")
    row = SluggedPost.objects.using("default").with_actor(READER).get(pk=1)
    row.refresh_from_db(using=OTHER, fields=["title"])
    assert (row._state.db, row.slug, row.title) == (OTHER, "theirs", None)
    assert redacted_fields(row) == {"title"}


@pytest.mark.parametrize("fields", [None, ["title"]], ids=["every field", "one field"])
def test_a_refresh_from_another_database_of_a_row_whose_identity_is_hidden(slugged, fields):
    """The identity can be a hidden field. The row read on the other database is decided,
    and its fields are hidden, under the identity stored there; what is asked about it
    afterwards is asked about that row."""
    install_schema(
        SLUGGED.replace(
            "permission read__title = owner",
            "permission read__slug = owner\n    permission read__title = owner + viewer",
        )
    )
    _grant("default", "blog/sluggedpost", "mine", "viewer")
    _grant(OTHER, "blog/sluggedpost", "theirs", "viewer")
    row = SluggedPost.objects.using("default").with_actor(READER).get(pk=1)
    assert (row.slug, row.title, redacted_fields(row)) == (None, "my title", {"slug"})
    row.refresh_from_db(using=OTHER, fields=fields)
    assert (row.slug, row.title, redacted_fields(row)) == (None, "their title", {"slug"})
    assert row._rebac_resource_id == "theirs"
    assert row.has_access("read")


@pytest.mark.parametrize("through", ["base manager", "scoped manager"])
def test_a_refresh_through_a_queryset_that_names_no_database_is_decided_where_it_reads(
    two, through
):
    """A queryset the caller passes is given no hint of the instance: with no router it
    reads the default database, whichever the row came from. That is another database's
    row, read on no decision."""
    Post._base_manager.using("default").filter(pk=1).update(title="default title")
    _grant(OTHER, "blog/post", 1, "owner")
    row = Post.objects.using(OTHER).with_actor(READER).get(pk=1)
    rows = (
        Post._base_manager.all() if through == "base manager" else Post.objects.with_actor(READER)
    )
    assert rows._db is None and rows.db == "default"
    with pytest.raises(PermissionDenied, match="cannot read blog/post:1"):
        row.refresh_from_db(from_queryset=rows)
    assert (row._state.db, row.title, row.body) == (OTHER, "t", "secret")
    _grant("default", "blog/post", 1, "viewer")
    row.refresh_from_db(from_queryset=rows)
    assert (row._state.db, row.title, row.body) == ("default", "default title", None)
    assert redacted_fields(row) == {"body"}


class _Cycling:
    """A router that picks a database for each read of the relationship model, in a cycle
    of three: no two successive questions of one check land the same way twice."""

    def __init__(self) -> None:
        self.turn = 0

    def db_for_read(self, model: Any, **hints: Any) -> str | None:
        if model is not Relationship:
            return None
        self.turn += 1
        return ("default", OTHER, OTHER)[self.turn % 3]


@pytest.mark.django_db(transaction=True)
def test_an_answer_kept_for_the_request_is_that_of_the_database_it_is_kept_under(two, settings):
    """The public check names no database and is decided where the router sends it. Inside
    an evaluator scope its answer is kept: under the database it was decided on, which the
    router is asked for once."""
    from rebac import ObjectRef, backend

    install_schema(PLAIN)
    _grant("default", "blog/post", 1, "owner")
    settings.DATABASE_ROUTERS = [_Cycling()]
    with evaluator_scope() as evaluator:
        answers = [
            evaluator.check(
                backend(), subject=READER, action="read", resource=ObjectRef("blog/post", "1")
            ).allowed
            for _turn in range(12)
        ]
        kept = {
            next(part for part in key if part in ("default", OTHER)): answer.allowed
            for key, answer in evaluator._check_cache.items()
        }
    assert kept == {"default": True, OTHER: False}
    assert set(answers) == {True, False}
