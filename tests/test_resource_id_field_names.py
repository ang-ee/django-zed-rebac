"""One helper names the fields that keep a model's resource id loaded; relation loading and the GraphQL optimizer both use it."""

from __future__ import annotations

from typing import Any

import pytest

from rebac._id import resource_id_field_names
from tests.testapp.models import (
    EncodedPost,
    NativeParentLinkedChild,
    Post,
    PropertyIdentityFolder,
    SluggedPost,
)


@pytest.mark.parametrize(
    ("model", "attr", "names"),
    [
        (Post, "pk", {"id"}),
        (SluggedPost, "slug", {"slug"}),
        # A relation is named by its field and by its column attribute.
        (Post, "folder", {"folder", "folder_id"}),
        (Post, "folder_id", {"folder", "folder_id"}),
        # A multi-table child's key is its link to the parent.
        (
            NativeParentLinkedChild,
            "pk",
            {"nativeparentlinkedresource_ptr", "nativeparentlinkedresource_ptr_id"},
        ),
        # No field of that name (a property): returned as given.
        (PropertyIdentityFolder, "public_identity", {"public_identity"}),
    ],
)
def test_the_names_that_keep_a_resource_id_loaded(model: Any, attr: str, names: set[str]) -> None:
    assert resource_id_field_names(model, attr) == names


def test_a_related_queryset_keeps_a_non_pk_id_loaded() -> None:
    from rebac.relation_loading import _ensure_resource_id_loaded

    queryset = _ensure_resource_id_loaded(SluggedPost.objects.only("title"), SluggedPost)
    assert queryset.query.deferred_loading == ({"title", "slug"}, False)


def test_the_graphql_optimizer_keeps_non_pk_ids_loaded_on_the_root_and_on_a_joined_model() -> None:
    pytest.importorskip("strawberry_django", reason="strawberry-graphql-django not installed")
    from rebac.graphql.strawberry_django import _ensure_resource_id_selected

    queryset = _ensure_resource_id_selected(
        EncodedPost.objects.select_related("folder").only("title", "folder__name")
    )
    assert queryset.query.deferred_loading == (
        {"title", "folder__name", "public_id", "folder__public_id"},
        False,
    )


def test_the_graphql_optimizer_has_no_copy_of_the_helper() -> None:
    pytest.importorskip("strawberry_django", reason="strawberry-graphql-django not installed")
    from rebac import relation_loading
    from rebac.graphql import strawberry_django

    for module in (relation_loading, strawberry_django):
        assert module.resource_id_field_names is resource_id_field_names
        assert not hasattr(module, "_resource_id_field_names")
