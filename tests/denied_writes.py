"""One world, and every kind of write a gate refuses in it.

Shared by ``test_denial_data.py`` (what the refusal carries) and
``test_denial_audit.py`` (the row it leaves). Each case is a write ``ALICE``
is refused, with the message 0.39.0 raised for it and what was refused: the
action, and the resource, a type and the world's rows the gate refused (it
names the first by id) or none where no single row was refused.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from types import SimpleNamespace

from django.db.models import F, OuterRef, Subquery
from django.db.models.expressions import RawSQL

from rebac import (
    ObjectRef,
    RelationshipTuple,
    SubjectRef,
    actor_context,
    generic_target,
    sudo,
    to_object_ref,
)
from rebac.testing import install_schema
from tests.testapp.models import Attachment, Folder, Post

ALICE = SubjectRef.of("auth/user", "alice")
SCHEMA = """
definition auth/user {}
definition blog/folder {
    relation owner: auth/user
    relation viewer: auth/user
    relation item: blog/post // rebac:field=posts
    permission read = owner + viewer
    permission write = owner
    permission delete = owner
}
definition blog/post {
    relation owner: auth/user
    relation editor: auth/user
    relation viewer: auth/user
    relation folder: blog/folder // rebac:field=folder
    permission read = (owner + editor) + viewer
    permission write = owner + editor
    permission write__title = owner
    permission read__body = owner
    permission delete = owner
    permission create = folder->write
}
definition test/attachment {
    relation folder: blog/folder // rebac:field=target
    relation post: blog/post // rebac:field=target
    permission create = folder->write + post->write
    permission write = folder->write + post->write
    permission delete = folder->write + post->write
    permission read = folder->read + post->read
}
"""


def build_world() -> SimpleNamespace:
    """ALICE owns ``mine`` and ``root``, views ``theirs`` and ``kid`` (a child of
    ``root``), edits ``edited`` and views ``viewed`` and ``also_viewed``."""
    local = install_schema(SCHEMA)
    with sudo(reason="test.fixture"):
        mine = Folder.objects.create(name="mine")
        theirs = Folder.objects.create(name="theirs")
        root = Folder.objects.create(name="root")
        world = SimpleNamespace(
            local=local,
            mine=mine,
            theirs=theirs,
            root=root,
            kid=Folder.objects.create(name="kid", parent=root),
            edited=Post.objects.create(title="edited", body="secret", folder=mine),
            viewed=Post.objects.create(title="viewed", body="secret", folder=mine),
            also_viewed=Post.objects.create(title="also viewed", body="secret", folder=mine),
        )
        world.edge = Attachment.objects.create(**generic_target(mine).lookups(Attachment, "target"))
    local.write_relationships(
        [
            RelationshipTuple(to_object_ref(row), relation, ALICE)
            for relation, rows in (
                ("owner", (world.mine, world.root)),
                ("viewer", (world.theirs, world.kid, world.viewed, world.also_viewed)),
                ("editor", (world.edited,)),
            )
            for row in rows
        ]
    )
    return world


def _posts():
    return Post.objects.with_actor(ALICE)


def _loaded(row):
    return type(row).objects.with_actor(ALICE).get(pk=row.pk)


def _save(world):
    row = _loaded(world.viewed)
    row.title = "retitled"
    row.save()


def _save_gated_field(world):
    row = _loaded(world.edited)
    row.title = "retitled"
    row.save()


def _save_hidden_field(world):
    row = _loaded(world.edited)
    row.body = "rewritten"
    row.save(update_fields=["body"])


def _save_expression(world):
    row = _loaded(world.edited)
    row.body = F("body")
    row.save(update_fields=["body"])


def _save_literal_sql(world):
    row = _loaded(world.edited)
    row.body = RawSQL(f'"{Post._meta.db_table}"."title"', [])
    row.save(update_fields=["body"])


def _gated_subquery():
    """The body of a post in the same folder, selected through the folder."""
    folders = Folder.objects.with_actor(ALICE).filter(pk=OuterRef("folder_id"))
    return Subquery(folders.values("posts__body")[:1])


def _save_subquery(world):
    row = _loaded(world.edited)
    row.body = _gated_subquery()
    row.save(update_fields=["body"])


def _save_moved_edge(world):
    row = _loaded(world.edge)
    row.object_id = world.root.pk
    row.save()


def _save_backed_edge(world):
    row = _loaded(world.edited)
    row.folder = world.theirs
    row.save()


def _add_to_collection(world):
    _loaded(world.viewed).collections.add(world.mine)


def _create(world):
    _posts().create(title="new", folder=world.theirs)


def _get_or_create(world):
    _posts().get_or_create(title="new", defaults={"folder": world.theirs})


def _update_or_create(world):
    _posts().update_or_create(pk=world.viewed.pk, defaults={"title": "retitled"})


def _delete(world):
    _loaded(world.viewed).delete()


def _delete_cascade(world):
    _loaded(world.root).delete()


def _update(world):
    _posts().update(body="rewritten")


def _update_gated_field(world):
    _posts().filter(pk=world.edited.pk).update(title="retitled")


def _update_expression(world):
    _posts().filter(pk=world.edited.pk).update(body=F("body"))


def _update_literal_sql(world):
    _posts().filter(pk=world.edited.pk).update(body=RawSQL("upper('x')", []))


def _update_subquery(world):
    _posts().filter(pk=world.edited.pk).update(body=_gated_subquery())


def _update_filtered_on_hidden_field(world):
    _posts().filter(body="secret").update(body="rewritten")


def _update_moved_edge(world):
    Attachment.objects.with_actor(ALICE).filter(pk=world.edge.pk).update(object_id=world.root.pk)


def _base_manager_update_moved_edge(world):
    """As a generic related manager's ``add()`` re-points an edge."""
    with actor_context(ALICE):
        Attachment._base_manager.filter(pk=world.edge.pk).update(object_id=world.root.pk)


def _update_unresolved_edge(world):
    _posts().filter(pk=world.edited.pk).update(folder_id=F("id"))


def _update_backed_edge(world):
    _posts().filter(pk=world.edited.pk).update(folder=world.theirs)


def _bulk_update(world):
    rows = list(_posts().filter(pk__in=[world.viewed.pk, world.also_viewed.pk]))
    for row in rows:
        row.title = "retitled"
    _posts().bulk_update(rows, ["title"])


def _queryset_delete(world):
    _posts().delete()


def _queryset_delete_filtered_on_hidden_field(world):
    _posts().filter(body="secret").delete()


def _queryset_delete_cascade(world):
    Folder.objects.with_actor(ALICE).filter(pk=world.root.pk).delete()


def _bulk_create(world):
    # In no folder: nothing grants its creation, and no backed edge changes.
    _posts().bulk_create([Post(title="new")])


def _bulk_create_over_conflicts(world):
    _posts().bulk_create(
        [Post(pk=world.edited.pk, title="overwritten", folder=world.mine)],
        update_conflicts=True,
        update_fields=["title"],
        unique_fields=["id"],
    )


@dataclass(frozen=True)
class Refused:
    """A write ALICE is refused: its message, and what the refusal names."""

    name: str
    write: Callable[[SimpleNamespace], None]
    message: str
    action: str
    resource_type: str
    # The world's rows the gate refused; none where no single row was.
    rows: tuple[str, ...] = ()

    def resource(self, world: SimpleNamespace) -> ObjectRef:
        """The first refused row by id, as text; the type alone for none."""
        ids = [str(getattr(world, name).pk) for name in self.rows]
        return ObjectRef(self.resource_type, min(ids, default=""))

    def text(self, world: SimpleNamespace) -> str:
        keys = {name: row.pk for name, row in vars(world).items() if name != "local"}
        return self.message.format(actor=ALICE, **keys)


OUTSIDE = "row outside actor scope. Bulk operations are all-or-nothing."
REFUSED = [
    Refused(
        "save",
        _save,
        "Denied: {actor} cannot write blog/post:{viewed}",
        "write",
        "blog/post",
        ("viewed",),
    ),
    Refused(
        "save of a gated field",
        _save_gated_field,
        "Denied: {actor} cannot write__title blog/post:{edited} "
        "(field 'title' requires write__title)",
        "write__title",
        "blog/post",
        ("edited",),
    ),
    Refused(
        "save of a hidden field",
        _save_hidden_field,
        "Cannot write redacted field(s) body on blog/post:{edited}: "
        "read__<field> denied on the loaded instance.",
        "write",
        "blog/post",
        ("edited",),
    ),
    Refused(
        "save of an expression over a hidden field",
        _save_expression,
        "Write expression reads denied field read__body.",
        "read__body",
        "blog/post",
        ("edited",),
    ),
    Refused(
        "save of literal SQL",
        _save_literal_sql,
        "Write expression has opaque SQL over a model with gated fields.",
        "write",
        "blog/post",
        ("edited",),
    ),
    Refused(
        "save of a subquery over a hidden field",
        _save_subquery,
        "Write expression reads a subquery over gated fields.",
        "write",
        "blog/post",
        ("edited",),
    ),
    Refused(
        "save that moves an edge",
        _save_moved_edge,
        "Cannot change object_id of Attachment under an actor: an edge's target is not "
        "moved. Delete the edge and create a new one.",
        "write",
        "test/attachment",
        ("edge",),
    ),
    Refused(
        "save that changes a backed edge",
        _save_backed_edge,
        "Denied: {actor} cannot write blog/folder:{theirs}",
        "write",
        "blog/folder",
        ("theirs",),
    ),
    Refused(
        "related-manager add",
        _add_to_collection,
        "Denied: {actor} cannot write blog/post:{viewed}",
        "write",
        "blog/post",
        ("viewed",),
    ),
    Refused(
        "create",
        _create,
        "Denied: {actor} cannot create blog/post:",
        "create",
        "blog/post",
    ),
    Refused(
        "get_or_create",
        _get_or_create,
        "Denied: {actor} cannot create blog/post:",
        "create",
        "blog/post",
    ),
    Refused(
        "update_or_create",
        _update_or_create,
        "Denied: {actor} cannot write blog/post:{viewed}",
        "write",
        "blog/post",
        ("viewed",),
    ),
    Refused(
        "delete",
        _delete,
        "Denied: {actor} cannot delete blog/post:{viewed}",
        "delete",
        "blog/post",
        ("viewed",),
    ),
    Refused(
        "delete that cascades to a refused row",
        _delete_cascade,
        "Denied: {actor} cannot delete blog/folder:{kid}",
        "delete",
        "blog/folder",
        ("kid",),
    ),
    Refused(
        "queryset update",
        _update,
        f"Bulk write: {OUTSIDE}",
        "write",
        "blog/post",
        ("viewed", "also_viewed"),
    ),
    Refused(
        "queryset update of a gated field",
        _update_gated_field,
        f"Bulk write__title: {OUTSIDE}",
        "write__title",
        "blog/post",
        ("edited",),
    ),
    Refused(
        "queryset update with an expression over a hidden field",
        _update_expression,
        "Bulk write expression reads denied field read__body.",
        "read__body",
        "blog/post",
        ("edited",),
    ),
    Refused(
        "queryset update with literal SQL",
        _update_literal_sql,
        "Write expression has opaque SQL over a model with gated fields.",
        "write",
        "blog/post",
    ),
    Refused(
        "queryset update with a subquery over a hidden field",
        _update_subquery,
        "Write expression reads a subquery over gated fields.",
        "write",
        "blog/post",
    ),
    Refused(
        "queryset update filtered on a hidden field",
        _update_filtered_on_hidden_field,
        "Cannot filter or order by gated field(s) read__body on Post under an actor: the rows "
        "matched, their number and their order would reveal the values. Filter on another "
        "column, or run it under sudo(reason=...).",
        "write",
        "blog/post",
    ),
    Refused(
        "queryset update that moves an edge",
        _update_moved_edge,
        "Cannot change object_id of Attachment under an actor: an edge's target is not "
        "moved. Delete the edge and create a new one.",
        "write",
        "test/attachment",
    ),
    Refused(
        "base-manager update that moves an edge",
        _base_manager_update_moved_edge,
        "Cannot change object_id of Attachment under an actor: an edge's target is not "
        "moved. Delete the edge and create a new one.",
        "write",
        "test/attachment",
    ),
    Refused(
        "queryset update of a backed edge by an expression",
        _update_unresolved_edge,
        "Bulk write cannot resolve a backed field expression; use checked saves or sudo.",
        "write",
        "blog/post",
    ),
    Refused(
        "queryset update of a backed edge",
        _update_backed_edge,
        "Bulk write: row outside actor scope.",
        "write",
        "blog/folder",
        ("theirs",),
    ),
    Refused(
        "bulk_update",
        _bulk_update,
        f"Bulk write: {OUTSIDE}",
        "write",
        "blog/post",
        ("viewed", "also_viewed"),
    ),
    Refused(
        "queryset delete",
        _queryset_delete,
        f"Bulk delete: {OUTSIDE}",
        "delete",
        "blog/post",
        ("edited", "viewed", "also_viewed"),
    ),
    Refused(
        "queryset delete filtered on a hidden field",
        _queryset_delete_filtered_on_hidden_field,
        "Cannot filter or order by gated field(s) read__body on Post under an actor: the rows "
        "matched, their number and their order would reveal the values. Filter on another "
        "column, or run it under sudo(reason=...).",
        "delete",
        "blog/post",
    ),
    Refused(
        "queryset delete that cascades to a refused row",
        _queryset_delete_cascade,
        "Denied: {actor} cannot delete blog/folder:{kid}",
        "delete",
        "blog/folder",
        ("kid",),
    ),
    Refused(
        "bulk_create",
        _bulk_create,
        "Denied: {actor} cannot create a proposed blog/post row.",
        "create",
        "blog/post",
    ),
    Refused(
        "bulk_create over conflicting rows",
        _bulk_create_over_conflicts,
        "Actor-scoped bulk_create(update_conflicts=True) cannot check write permissions on "
        "conflicting rows. Use checked saves or explicit sudo.",
        "write",
        "blog/post",
    ),
]
