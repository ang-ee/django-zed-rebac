"""A candidate's own relations can give a different answer from any stored row."""

import pytest
from django.core.exceptions import FieldFetchBlocked
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from rebac import (
    CheckResult,
    Consistency,
    MissingActorError,
    ObjectRef,
    RelationshipTuple,
    SchemaError,
    SubjectRef,
    actor_context,
    system_context,
    write_relationships,
)
from spec.app.models import Doc, Folder, TreeProxy, WriteChild, WriteFolder, WritePost
from spec.security import security_world
from spec.surfaces.library import observation_scope

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.contract("SURF.instance-candidate"),
]

OWNER = SubjectRef.of("auth/user", "1")
OTHER = SubjectRef.of("auth/user", "2")
OUTSIDER = SubjectRef.of("auth/user", "3")
DOCUMENTS = """
caveat verified(ok bool) { ok }
definition auth/user {}
definition spec/folder {
    relation editor: auth/user | auth/user with verified
    permission read = editor
    permission write = editor
}
definition spec/doc {
    relation folder: spec/folder // rebac:field=folder
    relation destination: spec/folder // rebac:field=generic_parent
    relation public_folder: spec/folder // rebac:const={"target_id":"1","filters":{"label":"public"}}
    relation reviewer: auth/user
    permission create = folder->write
    permission read = folder->read
    permission write = folder->write
    permission delete = folder->write
    permission share = destination->write
    permission publish = public_folder->write
    permission approve = reviewer
}
"""


@pytest.fixture(autouse=True, params=["denormalized", "registry"])
def layout(settings, request):
    settings.REBAC_LOCAL_BACKEND_STORAGE = request.param


@pytest.fixture
def documents():
    with security_world(DOCUMENTS):
        with system_context(reason="candidate fixture"):
            held = Folder.objects.create(pk=1)
            private = Folder.objects.create(pk=2)
            stored = Doc.objects.create(pk=1, folder=held, generic_parent=held)
        write_relationships(
            [
                RelationshipTuple(ObjectRef("spec/folder", "1"), "editor", OWNER),
                RelationshipTuple(ObjectRef("spec/folder", "1"), "editor", OTHER, "verified"),
                RelationshipTuple(ObjectRef("spec/doc", "1"), "reviewer", OWNER),
            ]
        )
        with observation_scope():
            yield stored, held, private


@pytest.mark.contract("SURF.instance-unsaved-other-actions", "SURF.instance-create-equals-gate")
@pytest.mark.parametrize("action", ["create", "read", "write", "delete", "share"])
@pytest.mark.parametrize("consistency", [None, Consistency.FULLY_CONSISTENT])
def test_proposed_parent_with_an_accessible_stored_row(documents, action, consistency):
    stored, held, private = documents
    with actor_context(OWNER):
        assert stored.check_access(action).allowed
        for parent, allowed in ((held, True), (private, False), (None, False)):
            candidate = Doc(folder=parent, generic_parent=parent)
            answer = candidate.check_candidate(action, consistency=consistency)
            assert answer.allowed is allowed
            ordinary = candidate.check_access(action, consistency=consistency)
            if action == "create":
                assert answer == ordinary
                assert candidate.check_save().allowed is allowed
            else:
                assert ordinary.allowed


@pytest.mark.contract("SURF.instance-unsaved-other-actions", "SURF.instance-loaded")
def test_borrowed_key_supplies_neither_columns_nor_tuples(documents):
    stored, held, private = documents
    with actor_context(OWNER):
        candidate = Doc(pk=stored.pk, folder=private, generic_parent=held)
        assert candidate.check_access("read").allowed
        assert stored.check_access("approve").allowed
        stored.folder = private
        assert stored.check_access("read").allowed
        with CaptureQueriesContext(connection) as queries:
            assert candidate.check_candidate("read") == CheckResult.no()
            assert candidate.check_candidate("share").allowed
            assert candidate.check_candidate("approve") == CheckResult.no()
            assert stored.check_candidate("read") == CheckResult.no()
        assert all(Doc._meta.db_table not in query["sql"] for query in queries)


def test_deferred_candidate_never_refreshes_its_row(documents):
    stored, held, _ = documents
    row = Doc.objects.with_actor(OWNER).only("pk").get(pk=stored.pk)
    with CaptureQueriesContext(connection) as queries, pytest.raises(FieldFetchBlocked):
        row.check_candidate("read")
    assert not queries
    assert row.folder_id == held.pk


@pytest.mark.contract("SURF.check-new-arrow-conditional", "SURF.instance-create-equals-gate")
def test_caveat_context_reaches_the_stored_target(documents):
    candidate = Doc(folder_id=1).with_actor(OTHER)
    for context, expected in (
        (None, CheckResult.conditional(("ok",))),
        ({"ok": True}, CheckResult.has()),
        ({"ok": False}, CheckResult.no()),
    ):
        assert candidate.check_candidate("read", context=context) == expected
        assert candidate.check_candidate("create", context=context) == expected
        assert candidate.check_access("create", context=context) == expected


@pytest.mark.contract("CONS.exact-snapshot-refused")
def test_consistency_refusal_matches_create(documents):
    candidate = Doc(folder_id=1).with_actor(OWNER)
    with pytest.raises(ValueError, match="exact historical snapshots") as create:
        candidate.check_access("create", consistency=Consistency.AT_EXACT_SNAPSHOT)
    with pytest.raises(ValueError) as read:
        candidate.check_candidate("read", consistency=Consistency.AT_EXACT_SNAPSHOT)
    assert read.value.args == create.value.args


@pytest.mark.contract("ENF.resolution-order", "ENF.pin-wins-over-ambient")
def test_candidate_resolves_instance_authority_first(documents):
    assert TreeProxy().check_candidate("read") == CheckResult.has(reason="no resource type")
    with pytest.raises(MissingActorError):
        Doc().check_candidate("read")
    with actor_context(OUTSIDER):
        assert Doc(folder_id=1).with_actor(OWNER).check_candidate("read").allowed
    with actor_context(OWNER):
        assert Doc(folder_id=1).with_actor(OUTSIDER).check_candidate("read") == CheckResult.no()
    with system_context(reason="candidate bypass"):
        assert Doc().check_candidate("read") == CheckResult.has(reason="unscoped")
        assert not Doc().with_actor(OWNER).check_candidate("read").allowed


@pytest.mark.contract("ENF.disabled-writes", "COST.disabled-no-statement")
def test_unenforced_candidate_needs_no_actor_or_query(settings):
    settings.REBAC_ENABLED = False
    with CaptureQueriesContext(connection) as queries:
        assert Doc().check_candidate("write") == CheckResult.has(reason="unscoped")
    assert not queries


@pytest.mark.contract("SURF.check-new-filtered-const", "ENF.proposed-relationships-hook")
def test_action_selects_its_own_constant_and_proposed_tuples(documents):
    candidate = Doc(label="public").with_actor(OWNER)
    assert candidate.check_candidate("publish").allowed
    candidate.label = "private"
    assert not candidate.check_candidate("publish").allowed
    assert not candidate.check_candidate("approve").allowed

    def proposed(*, using):
        assert using == "default"
        return {"reviewer": [OWNER]}

    candidate.proposed_relationships = proposed
    assert candidate.check_candidate("approve").allowed
    assert not candidate.check_candidate("create").allowed


@pytest.mark.contract("ENF.proposed-relationships-refusals")
@pytest.mark.parametrize("relation", ["folder", "public_folder"])
def test_hook_cannot_supply_a_library_owned_relation(documents, relation):
    candidate = Doc().with_actor(OWNER)
    candidate.proposed_relationships = lambda *, using: {relation: ()}
    with pytest.raises(SchemaError, match="must not supply library-owned relations"):
        candidate.check_candidate("approve")
    with pytest.raises(SchemaError, match="must not supply library-owned relations"):
        candidate.check_access("create")


@pytest.mark.second_database
@pytest.mark.django_db(transaction=True, databases=["default", "second"])
@pytest.mark.contract("ROUTE.write-gates-write-alias")
def test_candidate_reads_targets_and_calls_hook_on_write_alias():
    class PrimaryRouter:
        def db_for_write(self, model, **hints):
            return "second"

        def db_for_read(self, model, **hints):
            return "default"

    with security_world(DOCUMENTS, using="second"):
        with system_context(reason="write alias fixture"):
            Folder.objects.create(pk=1)
        write_relationships([RelationshipTuple(ObjectRef("spec/folder", "1"), "editor", OWNER)])
        candidate = Doc(folder_id=1).with_actor(OWNER)
        aliases = []

        def proposed(*, using):
            aliases.append(using)
            return {}

        candidate.proposed_relationships = proposed
        with override_settings(DATABASE_ROUTERS=[PrimaryRouter()]):
            assert candidate.check_candidate("read").allowed
        assert aliases == ["second"]


def test_write_requires_child_and_proposed_inherited_columns():
    schema = """
    caveat signed(signature bool) { signature }
    caveat verified(ok bool) { ok }
    definition auth/user {}
    definition writes/folder {
        relation editor: auth/user | auth/user with verified
        relation publisher: auth/user | auth/user with signed
    }
    definition writes/post {
        relation folder: writes/folder // rebac:field=folder
        permission write = folder->editor
    }
    definition writes/child {
        relation desk: writes/folder // rebac:const={"target_id":"1","filters":{"extra":"ready"}}
        permission read = desk->publisher
        permission write = desk->publisher
    }
    """
    with security_world(schema):
        with system_context(reason="inherited candidate fixture"):
            first = WriteFolder.objects.create(pk=1)
            second = WriteFolder.objects.create(pk=2)
            stored = WriteChild.objects.create(folder=first, extra="ready")
        desk = ObjectRef("writes/folder", "1")
        write_relationships(
            [
                RelationshipTuple(desk, "editor", OWNER),
                RelationshipTuple(desk, "publisher", OWNER),
                RelationshipTuple(desk, "editor", OTHER, "verified"),
                RelationshipTuple(desk, "publisher", OTHER, "signed"),
            ]
        )
        child = WriteChild(pk=stored.pk, folder=first, extra="ready").with_actor(OWNER)
        with CaptureQueriesContext(connection) as queries:
            assert child.check_candidate("write").allowed
            child.folder = second
            assert child.check_candidate("read").allowed
            assert child.check_candidate("write") == CheckResult.no()
            child.folder = first
            child.extra = "draft"
            assert child.check_candidate("write") == CheckResult.no()
        for model in (WritePost, WriteChild):
            assert all(model._meta.db_table not in query["sql"] for query in queries)

        child = WriteChild(folder=first, extra="ready").with_actor(OTHER)
        assert child.check_candidate("write") == CheckResult.conditional(("ok", "signature"))
        assert child.check_candidate("write", context={"ok": True, "signature": True}).allowed
        child.folder = second
        assert child.check_candidate("write") == CheckResult.no()
