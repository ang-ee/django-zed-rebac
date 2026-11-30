"""Two permission projections are equal only when they project the same permission.

``permission_expression`` kept the row's identity column in an attribute named
``identity``, the name Django's ``Expression`` compares and hashes by. Every
projection on a model was then equal to every other, whatever its action and
actor, and a grouped query that named two of them grouped by one: on SQLite a
row the actor may not read was counted among those they may; PostgreSQL refused
the statement.
"""

from __future__ import annotations

import pytest
from django.db.models import Count

from rebac import SubjectRef, permission_expression, sudo
from rebac.backends import reset_backend
from rebac.testing import install_schema
from tests.mechanism_policies import grant
from tests.testapp.models import Folder, Post

pytestmark = [pytest.mark.django_db, pytest.mark.pg_delta]

SCHEMA = """
definition auth/user {}
definition blog/folder {
    relation owner: auth/user
    permission read = owner
}
definition blog/post {
    relation owner: auth/user
    relation viewer: auth/user
    permission read = owner + viewer
    permission write = owner
}
"""
ALICE = SubjectRef.of("auth/user", "alice")
BOB = SubjectRef.of("auth/user", "bob")


@pytest.fixture
def posts():
    local = install_schema(SCHEMA)
    with sudo(reason="test rows"):
        owned, viewed, _neither = (Post.objects.create(title=title) for title in "abc")
    local.write_relationships(
        [
            grant("blog/post", owned.pk, "owner", ALICE),
            grant("blog/post", viewed.pk, "viewer", ALICE),
        ]
    )
    yield
    reset_backend()


def test_projections_compare_by_model_action_and_actor():
    read = permission_expression(Post, "read", actor=ALICE)
    assert read == permission_expression(Post, "read", actor=ALICE)
    assert hash(read) == hash(permission_expression(Post, "read", actor=ALICE))
    others = [
        permission_expression(Post, "write", actor=ALICE),
        permission_expression(Post, "read", actor=BOB),
        permission_expression(Folder, "read", actor=ALICE),
    ]
    for other in others:
        assert read != other
    assert len({read, *others}) == 4


def test_two_projections_are_two_columns_of_a_grouped_query(posts):
    read = permission_expression(Post, "read", actor=ALICE)
    write = permission_expression(Post, "write", actor=ALICE)
    rows = Post._base_manager.annotate(can_read=read, can_write=write)
    assert sorted(rows.values_list("title", "can_read", "can_write")) == [
        ("a", True, True),
        ("b", True, False),
        ("c", False, False),
    ]
    grouped = rows.values("can_read", "can_write").annotate(n=Count("pk")).order_by()
    assert sorted(grouped.values_list("can_read", "can_write", "n")) == [
        (False, False, 1),
        (True, False, 1),
        (True, True, 1),
    ]


def test_two_actors_projections_are_grouped_apart(posts):
    alice = permission_expression(Post, "read", actor=ALICE)
    bob = permission_expression(Post, "read", actor=BOB)
    grouped = (
        Post._base_manager.annotate(alice=alice, bob=bob)
        .values("alice", "bob")
        .annotate(n=Count("pk"))
        .order_by()
    )
    assert sorted(grouped.values_list("alice", "bob", "n")) == [(False, False, 1), (True, False, 2)]
