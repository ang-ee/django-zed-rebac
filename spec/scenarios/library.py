"""Materialize a world using only documented consumer APIs and Django writes."""

from contextlib import contextmanager

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.db import connections, transaction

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
from spec.databases import route_to
from spec.scenarios.data import Scenario

MODELS = {"spec/doc": Doc, "spec/folder": Folder}


@contextmanager
def materialize(scenario: Scenario, *, using="default"):
    """Commit before observing; flush each example's isolated worker database."""
    connection = connections[using]
    assert connection.get_autocommit() and not connection.in_atomic_block
    try:
        with zookie_scope(), route_to(using):
            with transaction.atomic(using=using):
                install_schema(scenario.zed, using=using)
                with system_context(reason="spec scenario materialization"):
                    for id_ in scenario.ids("auth/user"):
                        get_user_model().objects.create(pk=int(id_), username=f"spec-user-{id_}")
                    for row in scenario.rows:
                        values = {"pk": int(row.id)}
                        if row.type == "spec/doc":
                            values["label"] = f"doc-{row.id}"
                        MODELS[row.type].objects.create(**values)
                    # Populate every endpoint before linking cycles/forward
                    # references. MySQL checks foreign keys immediately; the
                    # committed world is identical on every vendor.
                    for row in scenario.rows:
                        links = {}
                        if row.parent is not None:
                            links["parent_id"] = row.parent
                        if row.type == "spec/doc" and row.folder is not None:
                            links["folder_id"] = row.folder
                        if row.generic_parent is not None:
                            target = row.generic_parent
                            model = (
                                get_user_model()
                                if target.type == "auth/user"
                                else MODELS[target.type]
                            )
                            links["content_type_id"] = (
                                ContentType.objects.db_manager(using).get_for_model(model).pk
                            )
                            links["object_id"] = target.id
                        if links:
                            MODELS[row.type].objects.filter(pk=int(row.id)).update(**links)
                # Backed edges are deliberately absent: their only local source
                # is the FK column. The other materializer projects the rows.
                write_relationships(
                    RelationshipTuple(
                        ObjectRef(fact.type, fact.id),
                        fact.relation,
                        SubjectRef.of(fact.subject.type, fact.subject.id, fact.subject.relation),
                        caveat_name=fact.caveat,
                        caveat_context=dict(fact.context),
                        expires_at=fact.expires_at,
                    )
                    for fact in scenario.facts
                )
            assert connection.get_autocommit() and not connection.in_atomic_block
        yield
    finally:
        reset_backend()
        # Django's public command also cleans audit and registry rows; no private
        # rebac table knowledge or hand-written SQL is needed.
        call_command("flush", database=using, interactive=False, verbosity=0)
