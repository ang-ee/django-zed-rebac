"""Omit is observable without knowing any private materialization markers."""

import pytest

from rebac import ObjectRef, RelationshipTuple, SubjectRef, system_context, write_relationships
from rebac.field_visibility import omitted_fields, redacted_fields
from spec.app.models import Doc, Folder
from spec.security import security_world
from spec.surfaces.library import observation_scope


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("ENF.field-omit", "ENF.field-redacted-fields-pure")
def test_omitted_fields_public_accessor(django_assert_num_queries):
    zed = """
definition spec/person {}
definition spec/doc {
    relation viewer: spec/person
    relation secret: spec/person
    permission read = viewer
    permission read__folder = secret
}
"""
    with security_world(zed):
        actor = SubjectRef.of("spec/person", "1")
        with system_context(reason="security fixture"):
            folder = Folder.objects.create(pk=1)
            Doc.objects.create(pk=1, folder=folder)
        write_relationships([RelationshipTuple(ObjectRef("spec/doc", "1"), "viewer", actor)])
        with observation_scope():
            omitted = Doc.objects.with_actor(actor).on_field_deny("omit").get(pk=1)
            redacted = Doc.objects.with_actor(actor).on_field_deny("redact").get(pk=1)
        with django_assert_num_queries(0):
            assert omitted_fields(omitted) == frozenset({"folder"})
            assert redacted_fields(omitted) == frozenset({"folder"})
            assert omitted_fields(redacted) == frozenset()
            assert omitted_fields(Doc()) == frozenset()
