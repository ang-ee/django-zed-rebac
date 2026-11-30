"""A policy does not name a database-generated column.

A generated column's value is not known before its row is written: Django
raises ``AttributeError`` reading it from an instance with no key, and looks
for a row that is not there when the key is set. The gates on the columns a
policy reads read each of them from the instance, so a filter that named a
generated column broke every insert of the model, system context included.
And no write names a generated column, so a write to the columns it is
computed from was not seen as a change to a column the policy reads.

The shape is refused (``rebac.E009``), as any filter that does not resolve:
the policy names the columns the value is computed from, which Django's
lookups express.
"""

from __future__ import annotations

import datetime
import json

import pytest

from rebac import ObjectRef, PermissionDenied, SchemaError, SubjectRef, sudo
from rebac.backends import backend as active_backend
from rebac.backends import reset_backend
from rebac.checks import check_field_backed_relations
from rebac.preflight import _check_new_model
from rebac.schema import parse_zed
from tests.backend_setup import install_schema

from .testapp.models import Folder, PublishedDoc

# The base column on SQLite and PostgreSQL: tier 2 runs these too.
pytestmark = [pytest.mark.django_db, pytest.mark.pg_delta]

READER = SubjectRef.of("auth/user", "reader")
WHEN = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
GENERATED = {"is_published": True}
COMPUTED_FROM = {"published_at__isnull": False}


def schema(filters: dict[str, object], *, relation: str | None = None) -> str:
    public = relation or (
        'relation public: site/audience // rebac:const={"target_id":"public","filters":'
        + json.dumps(filters)
        + "}"
    )
    return f"""
definition auth/user {{}}
definition site/audience {{ permission read = authenticated }}
definition blog/folder {{
    relation owner: auth/user
    permission read = owner
}}
definition blog/publisheddoc {{
    relation owner: auth/user
    {public}
    permission read = owner + public->read
    permission write = owner
    permission create = authenticated
}}
"""


@pytest.fixture
def backend():
    reset_backend()
    result = active_backend()
    yield result
    reset_backend()


def errors() -> list[str]:
    return [issue.msg for issue in check_field_backed_relations() if issue.id == "rebac.E009"]


def test_a_constant_filter_on_a_generated_column_is_refused(backend):
    backend.set_schema(parse_zed(schema(GENERATED)))
    [error] = errors()
    assert "blog/publisheddoc#public" in error
    assert "PublishedDoc.is_published is a generated column" in error
    assert "name the columns it is computed from" in error
    # Used, the backing is reported as any backing that does not resolve.
    with pytest.raises(SchemaError, match=r"rebac\.E009"):
        backend.has_access(
            subject=READER, action="read", resource=ObjectRef("blog/publisheddoc", "1")
        )
    with pytest.raises(SchemaError, match=r"rebac\.E009"):
        list(PublishedDoc.objects.with_actor(READER))
    # No gate reads the column from a new row any more: the insert that raised
    # AttributeError in every context is an insert.
    with sudo(reason="test row"):
        PublishedDoc.objects.create(title="stored")
    assert _check_new_model(PublishedDoc(), subject=READER, backend=backend).allowed
    # A create rule that reaches the backing is refused with it.
    backend.set_schema(
        parse_zed(schema(GENERATED).replace("create = authenticated", "create = public->read"))
    )
    with pytest.raises(ValueError, match="const backing is not resolvable"):
        _check_new_model(PublishedDoc(), subject=READER, backend=backend)


@pytest.mark.parametrize(
    "relation",
    [
        # A relation path's filters, on the source model and across it.
        'relation folder: blog/folder // rebac:field={"path":"folder",'
        '"filters":{"is_published":true}}',
        # An attribute backing's own column and its filters.
        'relation shown: auth/user // rebac:attribute={"field":"is_published"}',
    ],
    ids=["field filter", "attribute"],
)
def test_every_backing_that_names_a_generated_column_is_refused(backend, relation):
    text = schema({}, relation=relation).replace("+ public->read", "")
    if "rebac:attribute" in relation:
        # An attribute backing reads a column of the subject's model.
        text = text.replace("definition auth/user {}", "definition auth/user {}").replace(
            "relation shown: auth/user", "relation shown: blog/publisheddoc"
        )
    backend.set_schema(parse_zed(text))
    assert any("is_published is a generated column" in error for error in errors()), errors()


def test_a_filter_through_a_relation_to_a_generated_column_is_refused(backend):
    """The column is another model's: its rows' writes are gated the same way."""
    text = (
        schema({}, relation="relation owner2: auth/user")
        .replace(
            "definition blog/folder {\n    relation owner: auth/user",
            "definition blog/folder {\n    relation owner: auth/user\n"
            "    relation docs: blog/publisheddoc // rebac:field="
            '{"path":"published_docs","filters":{"published_docs__is_published":true}}',
        )
        .replace("+ public->read", "")
    )
    backend.set_schema(parse_zed(text))
    assert any(
        "blog/folder#docs" in error and "PublishedDoc.is_published is a generated column" in error
        for error in errors()
    ), errors()


def test_the_columns_it_is_computed_from_say_the_same(backend):
    """The rule on the base column: accepted, and every write and read of the model works."""
    install_schema(backend, parse_zed(schema(COMPUTED_FROM)))
    assert errors() == []
    with sudo(reason="test rows"):
        draft = PublishedDoc.objects.create(title="draft")
        shown = PublishedDoc.objects.create(title="shown", published_at=WHEN)
    draft.refresh_from_db()
    shown.refresh_from_db()
    assert (draft.is_published, shown.is_published) == (False, True)
    assert list(PublishedDoc.objects.with_actor(READER).values_list("title", flat=True)) == [
        "shown"
    ]
    # Under an actor a new row is created, in one row and in bulk.
    created = PublishedDoc(title="mine").with_actor(READER)
    created.save()
    PublishedDoc.objects.with_actor(READER).bulk_create([PublishedDoc(title="bulk")])
    assert PublishedDoc._base_manager.count() == 4
    # Publishing is a change to a column the policy reads: the reader, who owns
    # nothing, may not write the row.
    row = PublishedDoc.objects.with_actor(READER).get(pk=shown.pk)
    row.published_at = None
    with pytest.raises(PermissionDenied):
        row.save()


def test_a_generated_column_the_policy_does_not_name_is_no_obstacle(backend):
    install_schema(backend, parse_zed(schema({"kind": "note"})))
    assert errors() == []
    with sudo(reason="test rows"):
        folder = Folder.objects.create(name="f")
        row = PublishedDoc.objects.create(title="t", published_at=WHEN, folder=folder)
    row.refresh_from_db()
    assert row.is_published is True
    assert PublishedDoc.objects.with_actor(READER).count() == 1
