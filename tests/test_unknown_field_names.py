"""Where the engine looks a field up by name, a name that is no field is handled as it was, and nothing is written for one that cannot be looked up."""

from __future__ import annotations

from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import FieldDoesNotExist
from django.db import transaction

from rebac import (
    ObjectRef,
    PermissionDenied,
    RelationshipTuple,
    SubjectRef,
    backend,
    skeleton,
    sudo,
    write_relationships,
)
from rebac.backends import reset_backend
from rebac.field_visibility import projection_field_names
from rebac.schema import parse_zed
from tests.backend_setup import atomic_source_write, install_schema
from tests.testapp.models import Post

# ``write`` admits owners and editors; ``write__title`` admits owners only.
SCHEMA_TEXT = """
definition auth/user {}
definition blog/post {
    relation owner: auth/user
    relation editor: auth/user
    permission read = owner + editor
    permission write = owner + editor
    permission write__title = owner
    permission delete = owner
    permission create = owner
}
"""

# A filter whose lookup ends, after two relations, in a part that is no field.
SUFFIXED = """
definition auth/user {}
definition scope/thread {
    relation reader: auth/user
    permission read = reader
}
definition scope/message {
    relation thread: scope/thread // rebac:field=thread
    permission read = thread->read
}
definition scope/part {
    relation message: scope/message // rebac:field={"path":"message","filters":{"message__thread__isnull":false}}
    permission read = message->read
}
"""


@pytest.fixture(autouse=True)
def _setup_backend(db):
    reset_backend()
    install_schema(backend(), parse_zed(SCHEMA_TEXT))
    yield
    reset_backend()


def _user(name: str) -> Any:
    return atomic_source_write(get_user_model().objects.create, username=name, is_active=True)


def _post_of(user: Any, relation: str) -> Post:
    """A stored post ``user`` holds ``relation`` on, loaded as that user."""
    with sudo(reason="test.fixture"):
        created = Post.objects.create(title="original", body="original")
    write_relationships(
        [
            RelationshipTuple(
                resource=ObjectRef("blog/post", str(created.pk)),
                relation=relation,
                subject=SubjectRef.of("auth/user", str(user.pk)),
            )
        ]
    )
    return Post.objects.as_user(user).get(pk=created.pk)


def _stored(post: Post) -> Post:
    return Post._base_manager.get(pk=post.pk)


def test_a_projection_names_the_models_fields_and_leaves_out_other_names() -> None:
    names = projection_field_names(Post, ("title", "folder_id", "folder__name", "total", "pk"))
    assert names == {"title", "folder", "id"}


def test_an_update_naming_no_field_gets_djangos_error_under_field_gates() -> None:
    owner = _user("owner")
    post = _post_of(owner, "owner")
    with pytest.raises(FieldDoesNotExist, match="Post has no field named 'nope'"):
        Post.objects.as_user(owner).filter(pk=post.pk).update(nope=1)
    assert Post.objects.as_user(owner).filter(pk=post.pk).update(folder_id=None) == 1


def test_save_base_passes_a_name_that_is_no_field_and_still_gates_the_fields_named() -> None:
    """``save_base`` is given the names unchecked; ``save()`` has Django refuse an unknown one."""
    owner = _post_of(_user("owner"), "owner")
    owner.title = "by owner"
    owner.save_base(update_fields=["nope", "title"])
    assert _stored(owner).title == "by owner"

    editor = _post_of(_user("editor"), "editor")
    editor.title = "by editor"
    with pytest.raises(PermissionDenied, match="requires write__title"), transaction.atomic():
        editor.save_base(update_fields=["nope", "title"])
    assert _stored(editor).title == "original"
    editor.body = "by editor"
    editor.save_base(update_fields=["nope", "body"])
    assert _stored(editor).body == "by editor"


@pytest.mark.parametrize("relation", ["owner", "editor"])
def test_save_base_refuses_a_name_that_cannot_be_looked_up(relation: str) -> None:
    """An unhashable entry is a ``TypeError`` before anything is written, as it was."""
    post = _post_of(_user(relation), relation)
    post.title = "changed"
    with pytest.raises(TypeError, match="unhashable"), transaction.atomic():
        post.save_base(update_fields=[["title"]])
    with pytest.raises(TypeError, match="unhashable"), transaction.atomic():
        post.save(update_fields=[["title"]])
    assert _stored(post).title == "original"


def test_the_skeleton_follows_a_lookup_up_to_a_part_that_is_no_field() -> None:
    schema = parse_zed(SUFFIXED)
    install_schema(backend(), schema)
    found = skeleton.skeleton(schema)
    fields = {
        label: {field["name"] for field in model["fields"]}
        for label, model in found["models"].items()
    }
    assert fields == {
        "auth.User": {"id"},
        "testapp.ScopeThread": {"id"},
        "testapp.ScopeMessage": {"id", "thread"},
        "testapp.ScopePart": {"id", "message"},
    }
    # ``isnull`` ends the walk; it is not reported as a backing the export cannot describe.
    assert found["notes"] == []
