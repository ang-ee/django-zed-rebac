"""A write that cannot read the policy revision is not an ungated write.

A model write asks, once, which policy is published on its database
(``watch.published_revision``); with none there is nothing to gate, which is
the state before the first ``sync`` and while a migration has not yet created
the library's tables. Any ``DatabaseError`` from that read was taken for that
state: a cancelled statement, a timeout or a refused privilege left the write
that followed without the gates on the columns the policy reads. Now only an
alias whose catalog shows no revision column has no policy; every other
failure of the read is raised to the writer.
"""

from __future__ import annotations

import traceback
from contextlib import contextmanager, nullcontext
from typing import Any

import pytest
from django.db import DatabaseError, OperationalError, connection, transaction

from rebac import ObjectRef, PermissionDenied, SubjectRef, backend, sudo
from rebac.backends import reset_backend
from rebac.models import SchemaDefinition, SchemaPermission, SchemaRelation
from rebac.models.schema_write import schema_index_write
from rebac.watch import gate_policy, published_revision
from tests.mechanism_policies import grant
from tests.testapp.models import Folder, Post

pytestmark = [pytest.mark.django_db, pytest.mark.pg_delta]

EDITOR = SubjectRef.of("auth/user", "editor")
OWNER = SubjectRef.of("auth/user", "owner")
USER = [{"type": "auth/user"}]


@pytest.fixture
def collected():
    """A stored policy under which a folder is read by whoever reads a post collected in it.

    The editor owns the post and nothing of the folder. Collecting the post in
    the folder would let the editor read the folder, so it needs ``write`` on
    the folder: a gate on the many-to-many rows, which no model's own write
    check covers.
    """
    with schema_index_write("default"):
        SchemaDefinition.objects.create(resource_type="auth/user")
        post = SchemaDefinition.objects.create(resource_type="blog/post")
        folder = SchemaDefinition.objects.create(resource_type="blog/folder")
        for definition in (post, folder):
            SchemaRelation.objects.create(
                definition=definition, name="owner", allowed_subjects=USER
            )
            SchemaPermission.objects.create(definition=definition, name="write", expression="owner")
        SchemaPermission.objects.create(definition=post, name="read", expression="owner")
        SchemaRelation.objects.create(
            definition=folder,
            name="items",
            allowed_subjects=[{"type": "blog/post"}],
            backing={"kind": "fk", "path": "collected_posts"},
        )
        SchemaPermission.objects.create(
            definition=folder, name="read", expression="owner + items->read"
        )
    reset_backend()
    with sudo(reason="test rows"):
        row = Post.objects.create(title="t")
        folder_row = Folder.objects.create(name="theirs")
    backend().write_relationships(
        [
            grant("blog/post", row.pk, "owner", EDITOR),
            grant("blog/folder", folder_row.pk, "owner", OWNER),
        ]
    )
    yield row, folder_row
    reset_backend()


@contextmanager
def failing_revision_reads():
    """Fail the write gate's reads of the policy revision, as a statement timeout would.

    Only the reads ``published_revision`` makes: the schema loads of the
    permission checks around it read the revision too, and succeed.
    """
    seen = {"failed": 0}

    def wrapper(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
        if sql.lstrip().startswith('SELECT "rebac_schemageneration"."revision"') and any(
            frame.name == "published_revision" for frame in traceback.extract_stack()
        ):
            seen["failed"] += 1
            raise OperationalError("canceling statement due to statement timeout")
        return execute(sql, params, many, context)

    with connection.execute_wrapper(wrapper):
        yield seen


def _collected() -> int:
    return Post.collections.through._base_manager.count()


def _reads_the_folder(folder: Folder) -> bool:
    return backend().has_access(
        subject=EDITOR, action="read", resource=ObjectRef("blog/folder", str(folder.pk))
    )


def _add_forward(row: Post, folder: Folder) -> None:
    Post.objects.with_actor(EDITOR).get(pk=row.pk).collections.add(folder)


def _add_reverse(row: Post, folder: Folder) -> None:
    with sudo(reason="test load"):
        theirs = Folder.objects.get(pk=folder.pk)
    theirs.with_actor(EDITOR).collected_posts.add(Post.objects.with_actor(EDITOR).get(pk=row.pk))


ADDS = [_add_forward, _add_reverse]


@pytest.mark.parametrize("add", ADDS, ids=lambda add: add.__name__)
def test_the_gate_this_is_about_refuses_the_write(collected, add):
    """The control: with the revision read, the editor may not collect the post there."""
    row, folder = collected
    with pytest.raises(PermissionDenied), transaction.atomic():
        add(row, folder)
    assert _collected() == 0 and not _reads_the_folder(folder)


@pytest.mark.parametrize("add", ADDS, ids=lambda add: add.__name__)
@pytest.mark.parametrize("atomic", [False, True], ids=["autocommit", "atomic"])
def test_a_write_whose_revision_read_fails_stores_nothing(collected, add, atomic):
    row, folder = collected
    with transaction.atomic() if atomic else nullcontext():
        with (
            failing_revision_reads() as seen,
            pytest.raises(DatabaseError, match="statement timeout"),
        ):
            add(row, folder)
        assert seen["failed"] >= 1
        # The caller's transaction is still usable, and nothing was stored.
        assert _collected() == 0
    assert _collected() == 0 and not _reads_the_folder(folder)


@pytest.mark.parametrize("atomic", [False, True], ids=["autocommit", "atomic"])
def test_a_failed_read_is_raised_and_says_nothing_of_the_policy(collected, atomic):
    with transaction.atomic() if atomic else nullcontext():
        with failing_revision_reads(), pytest.raises(OperationalError, match="statement timeout"):
            published_revision("default", backend())
        with failing_revision_reads(), pytest.raises(OperationalError, match="statement timeout"):
            gate_policy("default")
        assert published_revision("default", backend())
        assert gate_policy("default") is not None


@pytest.mark.parametrize(
    "catalog",
    ["no table", "no revision column"],
)
def test_an_alias_whose_tables_are_not_migrated_has_no_policy(collected, monkeypatch, catalog):
    """While a migration runs the read fails because the table or the column is not there
    yet: that, and only that, is "no policy", and the migration's own writes proceed."""
    introspection = connection.introspection
    if catalog == "no table":
        tables = introspection.table_names
        monkeypatch.setattr(
            introspection,
            "table_names",
            lambda cursor=None, **kwargs: [
                name for name in tables(cursor, **kwargs) if name != "rebac_schemageneration"
            ],
        )
    else:
        described = introspection.get_table_description
        monkeypatch.setattr(
            introspection,
            "get_table_description",
            lambda cursor, table: [
                column for column in described(cursor, table) if column.name != "revision"
            ],
        )
    with failing_revision_reads():
        assert published_revision("default", backend()) is None
    with failing_revision_reads():
        assert gate_policy("default") is None


def test_a_catalog_that_cannot_be_read_raises_the_first_failure(collected, monkeypatch):
    def refused(cursor: Any = None, **kwargs: Any) -> list[str]:
        raise OperationalError("permission denied for schema public")

    monkeypatch.setattr(connection.introspection, "table_names", refused)
    with failing_revision_reads(), pytest.raises(OperationalError, match="statement timeout"):
        published_revision("default", backend())
