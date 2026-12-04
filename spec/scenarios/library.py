"""Materialize a world using only documented consumer APIs and Django writes."""

from contextlib import contextmanager

from django.contrib.auth import get_user_model
from django.db import transaction

from rebac import (
    ObjectRef,
    RelationshipTuple,
    SubjectRef,
    system_context,
    write_relationships,
    zookie_scope,
)
from rebac.backends import reset_backend
from rebac.testing import install_schema
from spec.app.models import Doc, Folder
from spec.scenarios.data import Scenario

MODELS = {"spec/doc": Doc, "spec/folder": Folder}


@contextmanager
def materialize(scenario: Scenario):
    """A savepoint per Hypothesis invocation, including replay and shrink calls."""
    try:
        with transaction.atomic(), zookie_scope():
            try:
                install_schema(scenario.zed)
                with system_context(reason="spec scenario materialization"):
                    for id_ in scenario.ids("auth/user"):
                        get_user_model().objects.create(pk=int(id_), username=f"spec-user-{id_}")
                    for row in scenario.rows:
                        values = {"pk": int(row.id), "parent_id": row.parent}
                        if row.type == "spec/doc":
                            values["folder_id"] = row.folder
                        MODELS[row.type].objects.create(**values)
                # Backed edges are deliberately absent: their only local source
                # is the FK column. The other materializer projects the rows.
                write_relationships(
                    RelationshipTuple(
                        ObjectRef(fact.type, fact.id),
                        fact.relation,
                        SubjectRef.of(fact.subject.type, fact.subject.id, fact.subject.relation),
                    )
                    for fact in scenario.facts
                )
                yield
            finally:
                transaction.set_rollback(True)
    finally:
        reset_backend()
