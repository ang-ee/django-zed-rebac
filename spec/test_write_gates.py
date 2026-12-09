"""A write never widens what anyone can do (invariant 5d, proposals 0011 and 0013).

Each test makes a public ORM write the rule refuses, then the same write once
the actor holds what the rule asks, so that a refusal of every such write
cannot pass. The oracle is the documented rule, read through public checks.
Literal SQL below is hostile input to the ORM, never fixture setup or an
oracle query. Each call records the statements it issued.
"""

from contextlib import contextmanager

import pytest
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db import connection, models, transaction
from django.db.models import Case, Exists, F, Func, Q, Subquery, Value, When
from django.db.models.expressions import RawSQL
from django.db.models.signals import m2m_changed
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from rebac import (
    MissingActorError,
    ObjectRef,
    PermissionDenied,
    RelationshipTuple,
    SubjectRef,
    actor_context,
    backend,
    sudo,
    to_subject_ref,
)
from rebac.testing import install_schema
from spec.app.models import (
    SENTINEL_KEY,
    Key,
    WriteAttachment,
    WriteChild,
    WriteDBFolder,
    WriteDBKeyed,
    WriteDBNote,
    WriteDBPost,
    WriteEntry,
    WriteFolder,
    WriteKeyed,
    WritePost,
    WriteProject,
    WriteRound,
    WriteShelf,
    WriteTask,
    WriteTicket,
    on_delete_calls,
    sentinel_user,
)
from spec.security import security_world
from spec.surfaces.library import observation_scope

pytestmark = pytest.mark.django_db(transaction=True)
A = SubjectRef.of("auth/user", "101")
B = SubjectRef.of("auth/user", "102")
STAR = SubjectRef.of("auth/user", "*")
INT = models.IntegerField()
CHAR = models.CharField()

POST = """
definition auth/user {}
definition writes/post {
 relation owner: auth/user
 relation viewer: auth/user
 relation locker: auth/user:*
 permission locked = locker
 permission read = owner + viewer
 permission write = owner
 permission delete = owner
}
"""
REVERSE = (
    POST
    + """
definition writes/folder {
 relation owner: auth/user
 relation viewer: auth/user
 relation items: writes/post // rebac:field=posts
 permission read = owner + items->read
 permission write = owner
 permission delete = owner
}
"""
)
THROUGH = REVERSE.replace("field=posts", "field=collected_posts")
DELETE = REVERSE.replace("owner + items->read", "viewer - items->locked")
SET_NULL = """
definition auth/user {}
definition writes/folder {
 relation owner: auth/user
 relation locked: auth/user:*
 permission read = owner
 permission write = owner
 permission delete = owner
}
definition writes/post {
 relation owner: auth/user
 relation viewer: auth/user
 relation folder: writes/folder // rebac:field=folder
 permission read = viewer - folder->locked
 permission write = owner
 permission delete = owner
}
"""
CASCADE = """
definition auth/user {}
definition writes/task {
 relation owner: auth/user
 permission read = owner
 permission write = owner
 permission delete = owner
}
definition writes/round {
 relation owner: auth/user
 relation viewer: auth/user
 relation banned: auth/user // rebac:field=project__task__asker
 permission read = viewer - banned
 permission write = owner
}
"""
EDIT_ONLY = """
definition auth/user {}
definition writes/round {
 relation owner: auth/user
 relation responders: auth/user // rebac:field=entries__responder
 permission read = owner + responders
 permission edit = owner
}
"""
FIELDS = """
definition auth/user {}
definition writes/post {
 relation owner: auth/user
 relation editor: auth/user
 permission read = owner + editor
 permission write = owner + editor
 permission read__body = owner
}
"""


@contextmanager
def world(zed):
    with security_world(zed), observation_scope():
        yield


def grant(row, relation, subject=A):
    types = {
        WritePost: "writes/post",
        WriteFolder: "writes/folder",
        WriteTask: "writes/task",
        WriteRound: "writes/round",
        WriteDBFolder: "writes/dbfolder",
        WriteDBPost: "writes/dbpost",
        WriteDBNote: "writes/dbnote",
        WriteTicket: "writes/ticket",
        WriteShelf: "writes/shelf",
        WriteKeyed: "writes/keyed",
        WriteDBKeyed: "writes/dbkeyed",
    }
    backend().write_relationships(
        [RelationshipTuple(ObjectRef(types[type(row)], str(row.pk)), relation, subject)]
    )


def readable(type_, row, subject=A):
    return backend().has_access(
        subject=subject, action="read", resource=ObjectRef(type_, str(row.pk))
    )


def counted(queries):
    counts = dict.fromkeys(("SELECT", "INSERT", "UPDATE", "DELETE", "OTHER"), 0)
    for query in queries:
        verb = query["sql"].lstrip().split()[0].upper()
        counts[verb if verb in counts else "OTHER"] += 1
    return counts


def allow(record_property, call):
    """Run an authorized public write and record the statements it issued, by verb.

    Transaction control and savepoints count as OTHER. Fixture and assertion
    reads are outside the count.
    """
    with CaptureQueriesContext(connection) as queries:
        result = call()
    record_property("spec.allowed_statements", counted(queries))
    return result


def deny(record_property, call, error=PermissionDenied):
    """Run a public write that the rule refuses, and record its statements.

    The outer rollback keeps a write that is wrongly admitted from changing the
    world; the assertion still fails when the call succeeds. The count covers
    the whole attempt, its denial audit included.
    """
    caught = None
    with transaction.atomic(), CaptureQueriesContext(connection) as queries:
        try:
            call()
        except error as exc:
            caught = exc
        transaction.set_rollback(True)
    record_property("spec.denied_statements", counted(queries))
    assert caught is not None, "Unauthorized public write succeeded"
    return caught


@pytest.mark.contract("ENF.delete-backed-edge")
@pytest.mark.parametrize("method", ["instance", "queryset", "base_manager"])
def test_delete_checks_backing_owner(record_property, method):
    with world(DELETE):
        with sudo(reason="write fixture"):
            folder = WriteFolder.objects.create()
            post = WritePost.objects.create(folder=folder)
        grant(post, "owner")
        grant(post, "locker", STAR)
        grant(folder, "viewer")
        assert not readable("writes/folder", folder)

        def remove():
            if method == "base_manager":
                return WritePost._base_manager.filter(pk=post.pk).delete()
            rows = WritePost.objects.with_actor(A).filter(pk=post.pk)
            return (rows.get() if method == "instance" else rows).delete()

        with actor_context(A):
            deny(record_property, remove)
        assert WritePost._base_manager.filter(pk=post.pk).exists()
        assert not readable("writes/folder", folder)
        grant(folder, "owner")
        with actor_context(A):
            allow(record_property, remove)
        assert readable("writes/folder", folder)


def reverse_world(*, post_owner=A, post_viewer=None):
    with sudo(reason="write fixture"):
        folder = WriteFolder.objects.create()
        post = WritePost.objects.create()
    grant(folder, "owner")
    grant(post, "owner", post_owner)
    if post_viewer:
        grant(post, "viewer", post_viewer)
    return folder, post


@pytest.mark.contract("ENF.reverse-add-moved-row")
def test_reverse_add_checks_moved_row(record_property):
    with world(REVERSE):
        folder, post = reverse_world(post_owner=B, post_viewer=A)
        folder = WriteFolder.objects.with_actor(A).get(pk=folder.pk)
        post = WritePost.objects.with_actor(A).get(pk=post.pk)
        with actor_context(A):
            deny(record_property, lambda: folder.posts.add(post, bulk=True))
        assert WritePost._base_manager.get(pk=post.pk).folder_id is None
        grant(post, "owner")
        allow(record_property, lambda: folder.posts.add(post, bulk=True))
        assert WritePost._base_manager.get(pk=post.pk).folder_id == folder.pk


@pytest.mark.contract("ENF.reverse-add-pin")
def test_reverse_add_uses_pin(record_property):
    with world(REVERSE):
        folder, post = reverse_world()
        grant(post, "owner", B)
        pinned = WriteFolder.objects.with_actor(A).get(pk=folder.pk).with_actor(B)
        # The ambient actor could write both rows; the pinned one cannot write the folder.
        with actor_context(A):
            deny(record_property, lambda: pinned.posts.add(post, bulk=True))
        assert WritePost._base_manager.get(pk=post.pk).folder_id is None
        grant(folder, "owner", B)
        with actor_context(A):
            allow(record_property, lambda: pinned.posts.add(post, bulk=True))
        assert WritePost._base_manager.get(pk=post.pk).folder_id == folder.pk


@pytest.mark.contract("ENF.reverse-add-pin")
def test_reverse_add_pin_beats_sudo(record_property):
    with world(REVERSE):
        folder, post = reverse_world(post_owner=B)
        pinned = WriteFolder.objects.with_actor(A).get(pk=folder.pk).with_actor(B)
        with sudo(reason="unrelated ambient bypass"):
            deny(record_property, lambda: pinned.posts.add(post, bulk=True))
        assert WritePost._base_manager.get(pk=post.pk).folder_id is None
        grant(folder, "owner", B)
        with sudo(reason="unrelated ambient bypass"):
            allow(record_property, lambda: pinned.posts.add(post, bulk=True))
        assert WritePost._base_manager.get(pk=post.pk).folder_id == folder.pk


@pytest.mark.contract("ENF.cascade-initiating-actor")
def test_cascade_uses_initiating_actor(record_property):
    with world(CASCADE):
        with sudo(reason="write fixture"):
            user = get_user_model().objects.create_user(username="cascade")
            task = WriteTask.objects.create(asker=user)
            project = WriteProject.objects.create(task=task)
            round_ = WriteRound.objects.create(project=project)
        grant(task, "owner")
        grant(round_, "viewer", to_subject_ref(user))
        grant(round_, "owner", B)
        assert not readable("writes/round", round_, to_subject_ref(user))
        task = WriteTask.objects.with_actor(A).get(pk=task.pk)
        # The ambient actor could write the round; the delete's own actor cannot.
        with actor_context(B):
            deny(record_property, task.delete)
        assert WriteProject._base_manager.filter(pk=project.pk).exists()
        assert not readable("writes/round", round_, to_subject_ref(user))
        grant(round_, "owner")
        with actor_context(B):
            allow(record_property, task.delete)
        assert readable("writes/round", round_, to_subject_ref(user))


def null_world(folder_model, post_model):
    with sudo(reason="write fixture"):
        folder = folder_model.objects.create()
        post = post_model.objects.create(folder=folder)
    grant(folder, "owner")
    grant(folder, "locked", STAR)
    grant(post, "viewer")
    grant(post, "owner", B)
    return folder, post


@pytest.mark.contract("ENF.cascade-initiating-actor")
def test_set_null_uses_initiating_actor(record_property):
    with world(SET_NULL):
        folder, post = null_world(WriteFolder, WritePost)
        assert not readable("writes/post", post)
        folder = WriteFolder.objects.with_actor(A).get(pk=folder.pk)
        with actor_context(B):
            deny(record_property, folder.delete)
        assert WritePost._base_manager.get(pk=post.pk).folder_id == folder.pk
        assert not readable("writes/post", post)
        grant(post, "owner")
        with actor_context(B):
            allow(record_property, folder.delete)
        assert WritePost._base_manager.get(pk=post.pk).folder_id is None
        assert readable("writes/post", post)


DB_SET_NULL = SET_NULL.replace("writes/folder", "writes/dbfolder").replace(
    "writes/post", "writes/dbpost"
)


@pytest.mark.contract("ENF.db-set-null-gated")
def test_database_set_null_checks_backing_owner(record_property):
    with world(DB_SET_NULL):
        folder, post = null_world(WriteDBFolder, WriteDBPost)
        assert not readable("writes/dbpost", post)
        folder = WriteDBFolder.objects.with_actor(A).get(pk=folder.pk)
        with actor_context(A):
            deny(record_property, folder.delete)
        assert WriteDBPost._base_manager.get(pk=post.pk).folder_id == folder.pk
        assert not readable("writes/dbpost", post)
        grant(post, "owner")
        with actor_context(B):
            allow(record_property, folder.delete)
        assert WriteDBPost._base_manager.get(pk=post.pk).folder_id is None
        assert readable("writes/dbpost", post)


@pytest.mark.contract("ENF.backed-edge-no-write-permission", "ENF.backed-edge-gate")
def test_edit_only_resource_has_no_implicit_exemption(record_property):
    with world(EDIT_ONLY):
        with sudo(reason="write fixture"):
            round_ = WriteRound.objects.create()
        user = get_user_model().objects.create_user(username="responder")
        assert not readable("writes/round", round_, to_subject_ref(user))
        deny(
            record_property,
            lambda: WriteEntry.objects.create(round=round_, responder=user),
            MissingActorError,
        )
        assert not WriteEntry._base_manager.exists()
        assert not readable("writes/round", round_, to_subject_ref(user))
        grant(round_, "owner")
        with actor_context(A), pytest.raises(PermissionDenied, match="declares no write"):
            WriteEntry.objects.create(round=round_, responder=user)
        install_schema(
            EDIT_ONLY.replace("permission edit", "permission write = owner\n permission edit")
        )
        with actor_context(A):
            allow(record_property, lambda: WriteEntry.objects.create(round=round_, responder=user))
        assert readable("writes/round", round_, to_subject_ref(user))


@pytest.mark.contract("ENF.m2m-watched-edge")
@pytest.mark.parametrize("method", ["create", "save", "get_or_create", "delete"])
def test_instance_through_write_checks_owners(record_property, method):
    with world(THROUGH):
        _, post = reverse_world()
        # The actor owns the post, not this folder.
        with sudo(reason="write fixture"):
            victim = WriteFolder.objects.create()
            if method == "delete":
                post.collections.add(victim)
        grant(victim, "owner", B)
        through = WritePost.collections.through
        values = {"writepost": post, "writefolder": victim}

        def write():
            if method == "save":
                through(**values).save()
            elif method == "delete":
                through.objects.get(**values).delete()
            else:
                getattr(through.objects, method)(**values)

        with actor_context(A):
            deny(record_property, write)
        assert through.objects.filter(**values).exists() == (method == "delete")
        grant(victim, "owner")
        with actor_context(A):
            allow(record_property, write)
        assert through.objects.filter(**values).exists() == (method != "delete")


def bad_case(posts, mine, victim, shape):
    exact = [When(pk=post.pk, then=Value(mine.pk)) for post in posts]
    shadow = {
        "negated": [When(~Q(pk=-1), then=Value(victim.pk))],
        "f_pk": [When(pk=F("pk"), then=Value(victim.pk))],
        "string_pk": [When(pk=str(post.pk), then=Value(victim.pk)) for post in posts],
        "value_pk": [When(pk=Value(post.pk), then=Value(victim.pk)) for post in posts],
    }[shape]
    return Case(*shadow, *exact, output_field=INT)


@pytest.mark.contract("ENF.bulk-update-watched-shape")
@pytest.mark.parametrize("shape", ["negated", "f_pk", "string_pk", "value_pk"])
@pytest.mark.parametrize("path", ["scoped", "base"])
def test_case_checks_database_destination(record_property, shape, path):
    with world(REVERSE):
        mine, post = reverse_world()
        with sudo(reason="write fixture"):
            victim = WriteFolder.objects.create()
            other = WritePost.objects.create()
        grant(other, "owner")
        expr = bad_case([post, other], mine, victim, shape)
        manager = WritePost.objects.with_actor(A) if path == "scoped" else WritePost._base_manager
        rows = manager.filter(pk__in=[post.pk, other.pk])
        with actor_context(A):
            deny(record_property, lambda: rows.update(folder=expr))
        assert not readable("writes/folder", victim)
        assert set(WritePost._base_manager.values_list("folder_id", flat=True)) == {None}
        # The same expression is written once the folder it evaluates to is writable.
        grant(victim, "owner")
        with actor_context(A):
            assert allow(record_property, lambda: rows.update(folder=expr)) == 2
        assert set(WritePost._base_manager.values_list("folder_id", flat=True)) == {victim.pk}


@pytest.mark.contract("ENF.m2m-watched-edge", "ENF.bulk-update-watched-shape")
def test_case_checks_through_destination(record_property):
    with world(THROUGH):
        mine, post = reverse_world()
        with sudo(reason="write fixture"):
            victim = WriteFolder.objects.create()
            post.collections.add(mine)
        through = WritePost.collections.through
        row = through.objects.get(writepost=post)
        expr = bad_case([row], mine, victim, "negated")
        rows = through.objects.filter(pk=row.pk)
        with actor_context(A):
            deny(record_property, lambda: rows.update(writefolder_id=expr))
        assert through.objects.get(pk=row.pk).writefolder_id == mine.pk
        grant(victim, "owner")
        with actor_context(A):
            assert allow(record_property, lambda: rows.update(writefolder_id=expr)) == 1
        assert through.objects.get(pk=row.pk).writefolder_id == victim.pk


def opaque(shape):
    table = connection.ops.quote_name(WritePost._meta.db_table)
    body = f'{table}."body"'

    def oracle(condition):
        return Case(
            When(condition, then=Value("leaked")), default=Value("public"), output_field=CHAR
        )

    return {
        "raw_in": lambda: oracle(
            Q(pk__in=RawSQL(f"SELECT id FROM {table} WHERE body LIKE %s", ["secret%"]))
        ),
        "raw_kwarg": lambda: oracle(
            Q(title=RawSQL(f"(SELECT 'public' FROM {table} WHERE body = 'secret')", []))
        ),
        "extra": lambda: oracle(Q(Exists(ContentType.objects.extra(where=[f"{body} = 'secret'"])))),
        "template": lambda: oracle(
            Q(
                title=Func(
                    F("title"),
                    template=f"(CASE WHEN {body} = 'secret' THEN 'public' END)",
                    output_field=CHAR,
                )
            )
        ),
        "annotation": lambda: RawSQL(body, [], output_field=CHAR),
        "subquery": lambda: Subquery(
            ContentType.objects.extra(select={"v": body}).values("v")[:1], output_field=CHAR
        ),
    }[shape]()


@pytest.mark.contract("ENF.write-expression-opaque-refused")
@pytest.mark.parametrize("shape", ["raw_in", "raw_kwarg", "extra", "template"])
@pytest.mark.parametrize("method", ["update", "save"])
def test_opaque_when_is_refused(record_property, shape, method):
    with world(FIELDS):
        with sudo(reason="write fixture"):
            post = WritePost.objects.create()
        grant(post, "editor")
        rows = WritePost.objects.with_actor(A).on_field_deny("redact").filter(pk=post.pk)
        row = rows.get()

        def write(expr):
            if method == "update":
                rows.update(title=expr)
            else:
                row.title = expr
                row.save(update_fields=["title"])

        deny(record_property, lambda: write(opaque(shape)))
        assert WritePost._base_manager.get(pk=post.pk).title == "public"
        # A compound expression over readable columns is written.
        safe = Case(
            When(pk=F("pk"), then=Value("allowed")), default=Value("unused"), output_field=CHAR
        )
        allow(record_property, lambda: write(safe))
        assert WritePost._base_manager.get(pk=post.pk).title == "allowed"


@pytest.mark.contract("ENF.write-expression-opaque-refused")
@pytest.mark.parametrize("shape", ["annotation", "alias", "template", "subquery"])
def test_opaque_destination_annotation_is_refused(record_property, shape):
    with world(FIELDS):
        with sudo(reason="write fixture"):
            post = WritePost.objects.create()
        grant(post, "editor")
        rows = WritePost.objects.with_actor(A).filter(pk=post.pk)
        expr = opaque("annotation" if shape == "alias" else shape)
        rows = rows.alias(destination=expr) if shape == "alias" else rows.annotate(destination=expr)
        deny(record_property, lambda: rows.update(title=F("destination")))
        assert WritePost._base_manager.get(pk=post.pk).title == "public"
        safe = WritePost.objects.with_actor(A).filter(pk=post.pk).alias(destination=F("title"))
        assert allow(record_property, lambda: safe.update(title=F("destination"))) == 1


@pytest.mark.contract("ENF.m2m-watched-edge")
def test_mti_related_write_checks_declaring_resource(record_property):
    zed = (
        POST.replace(
            "permission read = owner + viewer",
            "relation collections: writes/folder // rebac:field=collections\n"
            " permission read = owner + collections->read",
        )
        + """
definition writes/folder {
 relation owner: auth/user
 permission read = owner
 permission write = owner
}
"""
    )
    with world(zed):
        with sudo(reason="write fixture"):
            child = WriteChild.objects.create()
            folder = WriteFolder.objects.create()
        post = WritePost._base_manager.get(pk=child.pk)
        grant(post, "owner", B)
        grant(folder, "owner")
        with actor_context(A):
            deny(record_property, lambda: child.collections.add(folder))
        assert not WritePost.collections.through.objects.exists()
        grant(post, "owner")
        with actor_context(A):
            allow(record_property, lambda: child.collections.add(folder))
        assert WritePost.collections.through.objects.count() == 1


@pytest.mark.contract("ENF.m2m-watched-edge")
@pytest.mark.parametrize("method", ["bulk_create", "update", "delete"])
def test_through_base_manager_checks_owners(record_property, method):
    with world(THROUGH):
        mine, post = reverse_world()
        with sudo(reason="write fixture"):
            victim = WriteFolder.objects.create()
            if method != "bulk_create":
                post.collections.add(victim if method == "delete" else mine)
        through = WritePost.collections.through
        before = list(through.objects.values_list("writepost_id", "writefolder_id"))

        def write():
            base = through._base_manager
            if method == "bulk_create":
                base.bulk_create([through(writepost=post, writefolder=victim)])
            elif method == "update":
                base.filter(writepost=post).update(writefolder=victim)
            else:
                base.filter(writepost=post).delete()

        with actor_context(A):
            deny(record_property, write)
        assert list(through.objects.values_list("writepost_id", "writefolder_id")) == before
        grant(victim, "owner")
        with actor_context(A):
            allow(record_property, write)
        linked = through.objects.filter(writepost=post, writefolder=victim).exists()
        assert linked == (method != "delete")


CONST_FILTER = """
definition auth/user {}
definition writes/audience {
 relation member: auth/user
 permission read = member
}
definition writes/folder {
 relation owner: auth/user
 relation public: writes/audience // rebac:const={"target_id":"public","filters":{"active":true}}
 permission read = owner + public->read
 permission write = owner
}
"""


@pytest.mark.contract("ENF.base-manager-fk-edge-gated", "ENF.backed-edge-filtered-const")
def test_base_manager_scalar_checks_owner(record_property):
    with world(CONST_FILTER):
        with sudo(reason="write fixture"):
            folder = WriteFolder.objects.create()
        grant(folder, "owner", B)
        backend().write_relationships(
            [RelationshipTuple(ObjectRef("writes/audience", "public"), "member", A)]
        )
        assert not readable("writes/folder", folder)
        rows = WriteFolder._base_manager.filter(pk=folder.pk)
        with actor_context(A):
            deny(record_property, lambda: rows.update(active=True))
        assert not readable("writes/folder", folder)
        assert not WriteFolder._base_manager.get(pk=folder.pk).active
        grant(folder, "owner")
        with actor_context(A):
            assert allow(record_property, lambda: rows.update(active=True)) == 1
        assert readable("writes/folder", folder)


REVIEWED = """
definition auth/user {}
definition writes/dbpost {
 relation owner: auth/user
 relation reviewer: auth/user // rebac:field=reviewer
 permission read = owner + reviewer
 permission write = owner
}
"""


@pytest.mark.contract("ENF.third-party-db-set-null")
def test_third_party_database_set_null_checks_backing_owner(record_property):
    with world(REVIEWED):
        with sudo(reason="write fixture"):
            user = get_user_model().objects.create_user(username="reviewer")
            post = WriteDBPost.objects.create(reviewer=user)
        grant(post, "owner", B)
        with actor_context(A):
            deny(record_property, user.delete)
        assert WriteDBPost._base_manager.get(pk=post.pk).reviewer_id == user.pk
        with actor_context(B):
            allow(record_property, user.delete)
        assert WriteDBPost._base_manager.get(pk=post.pk).reviewer_id is None


NOTES = """
definition auth/user {}
definition writes/dbnote {
 relation owner: auth/user
 permission read = owner
 permission write = owner
 permission delete = owner
}
"""


@pytest.mark.contract("ENF.third-party-db-cascade-refused")
def test_third_party_database_cascade_into_resources_is_refused(record_property):
    with world(NOTES):
        with sudo(reason="write fixture"):
            user = get_user_model().objects.create_user(username="author")
            note = WriteDBNote.objects.create(author=user)
        grant(note, "owner")
        # Even an actor that may delete the note: the database would remove it unchecked.
        with actor_context(A):
            refused = deny(record_property, user.delete)
        assert "DB_CASCADE" in str(refused)
        assert WriteDBNote._base_manager.filter(pk=note.pk).exists()
        with sudo(reason="administrative delete"):
            allow(record_property, user.delete)
        assert not WriteDBNote._base_manager.filter(pk=note.pk).exists()


DEFAULTED = """
definition auth/user {}
definition writes/dbfolder {
 relation owner: auth/user
 permission read = owner
 permission write = owner
 permission delete = owner
}
definition writes/dbpost {
 relation owner: auth/user
 relation defaulted: writes/dbfolder // rebac:field=defaulted
 permission read = owner + defaulted->read
 permission write = owner
}
"""


@pytest.mark.contract("ENF.db-set-default-refused")
def test_watched_database_set_default_is_refused(record_property):
    with world(DEFAULTED):
        with sudo(reason="write fixture"):
            folder = WriteDBFolder.objects.create()
            post = WriteDBPost.objects.create(defaulted=folder)
        grant(folder, "owner")
        grant(post, "owner")
        folder = WriteDBFolder.objects.with_actor(A).get(pk=folder.pk)
        # The actor may write every row, but the database computes the value.
        with actor_context(A):
            refused = deny(record_property, folder.delete)
        assert "DB_SET_DEFAULT" in str(refused)
        assert WriteDBPost._base_manager.get(pk=post.pk).defaulted_id == folder.pk
        post = WriteDBPost.objects.with_actor(A).get(pk=post.pk)
        post.defaulted = None
        post.save()
        with actor_context(A):
            allow(record_property, folder.delete)
        assert not WriteDBFolder._base_manager.filter(pk=folder.pk).exists()


CHILD_REVERSE = (
    REVERSE
    + """
definition writes/child {
 relation owner: auth/user
 permission read = owner
 permission write = owner
}
"""
)


@pytest.mark.contract("ENF.mti-child-parent-edge")
@pytest.mark.parametrize("method", ["base_manager", "save"])
def test_mti_child_write_of_parent_column_checks_declaring_resource(record_property, method):
    with world(CHILD_REVERSE):
        with sudo(reason="write fixture"):
            child = WriteChild.objects.create()
            victim = WriteFolder.objects.create()
        backend().write_relationships(
            [
                RelationshipTuple(ObjectRef("writes/post", str(child.pk)), "owner", A),
                RelationshipTuple(ObjectRef("writes/child", str(child.pk)), "owner", A),
                RelationshipTuple(ObjectRef("writes/folder", str(victim.pk)), "owner", B),
            ]
        )

        def write():
            if method == "base_manager":
                WriteChild._base_manager.filter(pk=child.pk).update(folder=victim)
            else:
                row = WriteChild.objects.with_actor(A).get(pk=child.pk)
                row.folder = victim
                row.save()

        with actor_context(A):
            deny(record_property, write)
        assert not readable("writes/folder", victim)
        grant(victim, "owner")
        with actor_context(A):
            allow(record_property, write)
        assert WritePost._base_manager.get(pk=child.pk).folder_id == victim.pk


TICKETS = """
definition auth/user {}
definition writes/ticket {
 relation owner: auth/user
 relation handler: auth/user // rebac:field=handler
 relation reporter: auth/user // rebac:field=reporter
 permission read = owner + handler + reporter
 permission write = owner
}
"""


@pytest.mark.contract("ENF.tracked-model-delete-reach", "ENF.backed-edge-gate")
@pytest.mark.parametrize("column", ["handler", "reporter"])
def test_third_party_delete_computing_a_watched_value_is_refused(record_property, column):
    """``handler`` is ``SET_DEFAULT`` with a callable default, ``reporter`` ``SET()`` of a callable."""
    with world(TICKETS):
        with sudo(reason="write fixture"):
            sentinel = to_subject_ref(sentinel_user())
            user = get_user_model().objects.create_user(username=column)
            ticket = WriteTicket.objects.create(**{"handler": None, "reporter": None, column: user})
        grant(ticket, "owner", B)
        # Even an actor that may write the ticket: no owner collected the delete, and
        # the value written is the callable's to compute. Django's collection runs the
        # callable once; the gate does not run it again.
        for actor in (A, B):
            on_delete_calls.clear()
            with actor_context(actor):
                refused = deny(record_property, user.delete)
            assert column in str(refused)
            assert on_delete_calls["sentinel_user"] == 1
        assert getattr(WriteTicket._base_manager.get(pk=ticket.pk), f"{column}_id") == user.pk
        assert not readable("writes/ticket", ticket, sentinel)
        with sudo(reason="administrative delete"):
            allow(record_property, user.delete)
        assert readable("writes/ticket", ticket, sentinel)


@pytest.mark.contract("ENF.m2m-owner-write", "ENF.tracked-model-delete-reach")
def test_third_party_delete_removing_m2m_rows_checks_their_owner(record_property):
    with world(TICKETS):
        with sudo(reason="write fixture"):
            user = get_user_model().objects.create_user(username="watcher")
            ticket = WriteTicket.objects.create(handler=None)
            ticket.watchers.add(user)
        grant(ticket, "owner", B)
        watching = WriteTicket.watchers.through.objects.filter(writeticket_id=ticket.pk)
        # The ticket stays and loses an M2M row, which Django removes with a fast delete.
        with actor_context(A):
            deny(record_property, user.delete)
        assert watching.exists()
        with actor_context(B):
            allow(record_property, user.delete)
        assert not watching.exists()


@pytest.mark.contract("ENF.base-manager-fk-edge-gated", "ENF.backed-edge-gate")
def test_base_manager_bulk_create_checks_backing_owner(record_property):
    with world(REVERSE):
        with sudo(reason="write fixture"):
            folder = WriteFolder.objects.create()
        grant(folder, "owner", B)

        def create():
            WritePost._base_manager.bulk_create([WritePost(folder=folder)])

        with actor_context(A):
            deny(record_property, create)
        assert not WritePost._base_manager.exists()
        grant(folder, "owner")
        with actor_context(A):
            allow(record_property, create)
        assert WritePost._base_manager.filter(folder=folder).count() == 1


@pytest.mark.contract("ENF.tracked-bulk-conflicts-watched", "ENF.base-manager-fk-edge-gated")
def test_base_manager_upsert_of_watched_column_is_refused(record_property):
    with world(REVERSE):
        mine, post = reverse_world()
        with sudo(reason="write fixture"):
            theirs = WriteFolder.objects.create()
            WritePost._base_manager.filter(pk=post.pk).update(folder=mine)
        grant(theirs, "owner")

        def move():
            WritePost._base_manager.bulk_create(
                [WritePost(pk=post.pk, folder=theirs)],
                update_conflicts=True,
                update_fields=["folder"],
                unique_fields=(
                    ["id"] if connection.features.supports_update_conflicts_with_target else None
                ),
            )

        # The actor may write both folders: an upsert cannot check the row it updates.
        with actor_context(A):
            deny(record_property, move)
        assert WritePost._base_manager.get(pk=post.pk).folder_id == mine.pk
        with sudo(reason="administrative import"):
            allow(record_property, move)
        assert WritePost._base_manager.get(pk=post.pk).folder_id == theirs.pk


ROUNDS = EDIT_ONLY.replace("permission edit = owner", "permission write = owner")


@pytest.mark.contract("ENF.tracked-model-delete-reach")
def test_third_party_delete_gates_its_collection_once(record_property):
    """The statements the gate adds to a third-party delete do not grow with its dependants."""
    with world(ROUNDS):
        with sudo(reason="write fixture"):
            round_ = WriteRound.objects.create()
        grant(round_, "owner")
        added = {}
        for size in (2, 60):
            issued = []
            for gated in (True, False):
                with sudo(reason="write fixture"):
                    user = get_user_model().objects.create_user(username=f"u{size}{gated}")
                    WriteEntry.objects.bulk_create(
                        [WriteEntry(round=round_, responder=user) for _ in range(size)]
                    )
                scope = actor_context(A) if gated else sudo(reason="ungated baseline")
                with scope, CaptureQueriesContext(connection) as queries:
                    user.delete()
                issued.append(len(queries))
            added[size] = issued[0] - issued[1]
        record_property("spec.gate_statements", added)
        assert added[60] == added[2]


KEYED = """
definition auth/user {}
definition spec/key {}
definition writes/keyed {
 relation owner: auth/user
 relation set_null: spec/key // rebac:field=set_null
 relation set_default: spec/key // rebac:field=set_default
 relation set_callable: spec/key // rebac:field=set_callable
 relation set_default_callable: spec/key // rebac:field=set_default_callable
 permission read = owner + set_null + set_default + set_callable + set_default_callable
 permission write = owner
}
definition writes/dbkeyed {
 relation owner: auth/user
 relation db_set_null: spec/key // rebac:field=db_set_null
 permission read = owner + db_set_null
 permission write = owner
}
"""
SENTINEL = SubjectRef.of("spec/key", str(SENTINEL_KEY))


def keyed(column, key):
    """A resource row whose foreign key ``column`` names ``key``; its other keys name none."""
    if column == "db_set_null":
        return WriteDBKeyed.objects.create(db_set_null=key)
    columns = ("set_null", "set_default", "set_callable", "set_default_callable")
    return WriteKeyed.objects.create(**{name: key if name == column else None for name in columns})


def stored_key(row, column):
    return getattr(type(row)._base_manager.get(pk=row.pk), f"{column}_id")


def keyed_world(column):
    with sudo(reason="write fixture"):
        Key.objects.create(pk=SENTINEL_KEY)
        key = Key.objects.create()
        row = keyed(column, key)
    grant(row, "owner", B)
    return key, row


@pytest.mark.contract("ENF.tracked-model-delete-reach", "ENF.backed-edge-gate")
@pytest.mark.parametrize("column", ["set_null", "set_default", "db_set_null"])
def test_untracked_subject_delete_checks_backing_owner(record_property, column):
    """``Key`` is a registered subject that no setting tracks; its delete is gated as a user's."""
    with world(KEYED):
        key, row = keyed_world(column)
        type_ = "writes/dbkeyed" if column == "db_set_null" else "writes/keyed"
        assert not readable(type_, row, SENTINEL)
        # Django or the database writes null, or the constant default, over the key.
        with actor_context(A):
            deny(record_property, key.delete)
        assert stored_key(row, column) == key.pk
        with actor_context(B):
            allow(record_property, key.delete)
        assert stored_key(row, column) == (SENTINEL_KEY if column == "set_default" else None)
        assert readable(type_, row, SENTINEL) is (column == "set_default")


@pytest.mark.contract("ENF.tracked-model-delete-reach", "ENF.backed-edge-gate")
@pytest.mark.parametrize("column", ["set_callable", "set_default_callable"])
def test_untracked_subject_delete_computing_a_watched_value_is_refused(record_property, column):
    with world(KEYED):
        key, row = keyed_world(column)
        # A holds nothing on the row and B may write it: either way the value written is
        # the callable's to compute. It runs once, in Django's collection.
        for actor in (A, B):
            on_delete_calls.clear()
            with actor_context(actor):
                refused = deny(record_property, key.delete)
            assert column in str(refused)
            assert on_delete_calls["sentinel_key"] == 1
        assert stored_key(row, column) == key.pk
        assert not readable("writes/keyed", row, SENTINEL)
        with sudo(reason="administrative delete"):
            allow(record_property, key.delete)
        assert stored_key(row, column) == SENTINEL_KEY
        assert readable("writes/keyed", row, SENTINEL)


@pytest.mark.contract("ENF.tracked-model-delete-reach")
def test_untracked_subject_delete_stays_gated_once_untracked_again(record_property):
    """Listing ``Key`` in REBAC_TRACKED_MODELS and removing it again leaves its deletes gated."""
    with override_settings(REBAC_TRACKED_MODELS=["spec_app.key"]):
        pass
    with world(KEYED):
        key, row = keyed_world("set_default")
        with actor_context(A):
            deny(record_property, key.delete)
        assert stored_key(row, "set_default") == key.pk


@pytest.mark.contract("ENF.tracked-model-delete-reach")
def test_untracked_subject_delete_gates_its_collection_once(record_property):
    """The statements the gate adds to a delete of a key do not grow with its dependants."""
    with world(KEYED):
        issued, added = {}, {}
        for size in (2, 500):
            counts = []
            for gated in (True, False):
                with sudo(reason="write fixture"):
                    key = Key.objects.create()
                    WriteKeyed.objects.bulk_create(
                        [
                            WriteKeyed(set_null=key, set_default=None, set_default_callable=None)
                            for _ in range(size)
                        ]
                    )
                    # MySQL does not return generated keys from bulk_create.
                    rows = list(WriteKeyed.objects.filter(set_null=key))
                backend().write_relationships(
                    [
                        RelationshipTuple(ObjectRef("writes/keyed", str(row.pk)), "owner", A)
                        for row in rows
                    ]
                )
                scope = actor_context(A) if gated else sudo(reason="ungated baseline")
                pk = key.pk
                with scope, CaptureQueriesContext(connection) as queries:
                    key.delete()
                counts.append(len(queries))
                assert not WriteKeyed._base_manager.filter(set_null=pk).exists()
            issued[size] = counts
            added[size] = counts[0] - counts[1]
        record_property("spec.delete_statements", issued)
        record_property("spec.gate_statements", added)
        assert added[500] == added[2]


@pytest.mark.contract("ENF.delete-backed-edge", "ENF.m2m-owner-write")
def test_delete_leaves_unread_rows_to_a_fast_delete(record_property):
    """Through rows of a deleted owner that no backing reads are not loaded one by one."""
    with world(REVERSE):
        issued = {}
        for size in (2, 250):
            with sudo(reason="write fixture"):
                post = WritePost.objects.create()
                folders = WriteFolder.objects.bulk_create(
                    [WriteFolder(pk=size * 1000 + index) for index in range(size)]
                )
                post.collections.add(*folders)
            grant(post, "owner")
            loaded = WritePost.objects.with_actor(A).get(pk=post.pk)
            with actor_context(A), CaptureQueriesContext(connection) as queries:
                loaded.delete()
            issued[size] = counted(queries)
            assert not WritePost.collections.through.objects.filter(writepost_id=post.pk).exists()
        record_property("spec.allowed_statements", issued)
        assert issued[250] == issued[2]


@pytest.mark.contract("ENF.m2m-owner-write", "ENF.delete-backed-edge")
def test_delete_reaching_through_rows_from_their_target_checks_the_owner(record_property):
    with world(REVERSE):
        with sudo(reason="write fixture"):
            folder = WriteFolder.objects.create()
            post = WritePost.objects.create()
            post.collections.add(folder)
        grant(folder, "owner")
        grant(post, "owner", B)
        folder = WriteFolder.objects.with_actor(A).get(pk=folder.pk)
        # The post stays and loses an M2M row: its owner's write is asked.
        with actor_context(A):
            deny(record_property, folder.delete)
        assert WritePost.collections.through.objects.filter(writepost_id=post.pk).exists()
        grant(post, "owner")
        with actor_context(A):
            allow(record_property, folder.delete)
        assert not WritePost.collections.through.objects.exists()


SHELVES = """
definition auth/user {}
definition writes/shelf {
 relation owner: auth/user
 permission read = owner
 permission write = owner
}
definition writes/attachment {
 relation shelf: writes/shelf // rebac:field=target
 permission read = shelf->read
 permission write = shelf->write
 permission create = shelf->write
 permission delete = shelf->write
}
"""


@pytest.mark.contract("ENF.gfk-no-move", "ENF.reverse-add-pin")
def test_generic_relation_add_uses_pin_over_sudo(record_property):
    with world(SHELVES):
        with sudo(reason="write fixture"):
            mine = WriteShelf.objects.create()
            other = WriteShelf.objects.create()
            attachment = WriteAttachment.objects.create(target=mine)
        grant(mine, "owner")
        loaded = WriteAttachment._base_manager.get(pk=attachment.pk)
        pinned = WriteShelf._base_manager.get(pk=other.pk).with_actor(B)
        with sudo(reason="unrelated ambient bypass"):
            deny(record_property, lambda: pinned.attachments.add(loaded, bulk=True))
        assert WriteAttachment._base_manager.get(pk=attachment.pk).object_id == mine.pk
        unpinned = WriteShelf._base_manager.get(pk=other.pk)
        with sudo(reason="administrative move"):
            allow(record_property, lambda: unpinned.attachments.add(loaded, bulk=True))
        assert WriteAttachment._base_manager.get(pk=attachment.pk).object_id == other.pk


CHILD_DELETE = (
    REVERSE
    + """
definition writes/child {
 relation owner: auth/user
 permission read = owner
 permission write = owner
 permission delete = owner
}
"""
)


@pytest.mark.contract("ENF.mti-child-parent-edge", "ENF.delete-backed-edge")
def test_mti_child_delete_keeping_parents_checks_its_own_table(record_property):
    with world(CHILD_DELETE):
        with sudo(reason="write fixture"):
            folder = WriteFolder.objects.create()
            child = WriteChild.objects.create(folder=folder)
        backend().write_relationships(
            [
                RelationshipTuple(ObjectRef("writes/post", str(child.pk)), "owner", A),
                RelationshipTuple(ObjectRef("writes/child", str(child.pk)), "owner", A),
                RelationshipTuple(ObjectRef("writes/folder", str(folder.pk)), "owner", B),
            ]
        )
        assert readable("writes/folder", folder)
        loaded = WriteChild.objects.with_actor(A).get(pk=child.pk)
        # A full delete removes the parent row and its folder edge.
        with actor_context(A):
            deny(record_property, loaded.delete)
        # Keeping the parent keeps the edge: only the child's own row goes.
        with actor_context(A):
            allow(record_property, lambda: loaded.delete(keep_parents=True))
        assert not WriteChild._base_manager.filter(pk=child.pk).exists()
        assert WritePost._base_manager.get(pk=child.pk).folder_id == folder.pk
        assert readable("writes/folder", folder)


@pytest.mark.contract("ENF.m2m-watched-edge")
def test_pinned_m2m_call_runs_without_ambient_sudo(record_property):
    with world(THROUGH):
        mine, post = reverse_world()
        with sudo(reason="write fixture"):
            victim = WriteFolder.objects.create()
        grant(victim, "owner", B)
        through = WritePost.collections.through
        pinned = WriteFolder.objects.with_actor(A).get(pk=mine.pk)

        def file_twice(sender, instance, action, **kwargs):
            # A consumer handler that files the post in a second folder too.
            if action == "post_add" and instance.pk == mine.pk:
                through._base_manager.bulk_create(
                    [through(writepost_id=post.pk, writefolder_id=victim.pk)]
                )

        m2m_changed.connect(file_twice, sender=through, dispatch_uid="spec.file_twice")
        try:
            with sudo(reason="unrelated ambient bypass"):
                deny(record_property, lambda: pinned.collected_posts.add(post))
            assert not through.objects.exists()
            grant(victim, "owner")
            with sudo(reason="unrelated ambient bypass"):
                allow(record_property, lambda: pinned.collected_posts.add(post))
            assert through.objects.filter(writepost_id=post.pk).count() == 2
        finally:
            m2m_changed.disconnect(sender=through, dispatch_uid="spec.file_twice")
