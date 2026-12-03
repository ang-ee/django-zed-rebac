"""``REBAC_ENABLED = False``: nothing is checked, scoped, guarded or redacted."""

from __future__ import annotations

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from rebac import (
    MissingActorError,
    ObjectRef,
    RelationshipTuple,
    SubjectRef,
    actor_context,
    require_permission,
)
from rebac.backends import backend
from rebac.checks import check_permissions_enforced
from rebac.field_visibility import redacted_fields
from rebac.testing import install_schema
from tests.testapp.models import ScopeMessage, ScopePart, ScopeThread

pytestmark = [pytest.mark.django_db, pytest.mark.pg_delta]
MEMBER = SubjectRef.of("auth/user", "member")
OUTSIDER = SubjectRef.of("auth/user", "outsider")

SCHEMA = """
definition auth/user {}
definition scope/thread {
    relation reader: auth/user
    permission read = reader
    permission write = reader
    permission delete = reader
    permission create = reader
    permission read__label = nil
}
definition scope/message {
    relation thread: scope/thread // rebac:field=thread
    permission read = thread->read
    permission create = thread->write
    permission write = thread->write
    permission delete = thread->write
}
definition scope/part {
    relation message: scope/message // rebac:field=message
    permission read = message->read
}
"""


@pytest.fixture
def world():
    """Two threads, the member reads the first; a message and a part under each."""
    local = install_schema(SCHEMA)
    ScopeThread._base_manager.bulk_create(
        [ScopeThread(id=1, label="one"), ScopeThread(id=2, label="two")]
    )
    ScopeMessage._base_manager.bulk_create(
        [ScopeMessage(id=1, thread_id=1), ScopeMessage(id=2, thread_id=2)]
    )
    ScopePart._base_manager.bulk_create(
        [ScopePart(id=n, message_id=n, fragment_id=n) for n in (1, 2)]
    )
    local.write_relationships([RelationshipTuple(ObjectRef("scope/thread", "1"), "reader", MEMBER)])
    return local


def permission_statements(statements: list[str]) -> list[str]:
    return [sql for sql in statements if "rebac_" in sql]


def test_enforced_by_default(world):
    assert list(ScopeThread.objects.with_actor(MEMBER).values_list("pk", flat=True)) == [1]
    assert list(ScopeThread.objects.with_actor(OUTSIDER)) == []
    with pytest.raises(MissingActorError):
        list(ScopeThread.objects.all())
    assert not world.check_access(
        subject=OUTSIDER, action="read", resource=ObjectRef("scope/thread", "1")
    ).allowed
    assert check_permissions_enforced() == []


def test_every_read_is_the_plain_read(world, settings):
    settings.REBAC_ENABLED = False
    with CaptureQueriesContext(connection) as captured:
        # No actor, an actor that holds nothing, an actor that holds something: the same rows.
        assert sorted(ScopeThread.objects.values_list("pk", flat=True)) == [1, 2]
        assert sorted(ScopeThread.objects.with_actor(OUTSIDER).values_list("pk", flat=True)) == [
            1,
            2,
        ]
        with actor_context(MEMBER):
            assert ScopeMessage.objects.count() == 2
            assert ScopePart.objects.filter(message__thread_id=2).exists()
    statements = [query["sql"] for query in captured.captured_queries]
    assert len(statements) == 4 and not permission_statements(statements)


def test_related_rows_load_without_a_guard_or_a_scope(world, settings):
    settings.REBAC_ENABLED = False
    with CaptureQueriesContext(connection) as captured:
        parts = list(
            ScopePart.objects.with_actor(OUTSIDER)
            .rebac_select_related("message__thread")
            .order_by("pk")
        )
        threads = list(
            ScopeThread.objects.with_actor(OUTSIDER)
            .order_by("pk")
            .rebac_prefetch_related("scopemessage_set__scopepart_set")
        )
    assert [part.message.thread.pk for part in parts] == [1, 2]
    assert [[m.pk for m in t.scopemessage_set.all()] for t in threads] == [[1], [2]]
    statements = [query["sql"] for query in captured.captured_queries]
    # One joined statement, then a thread statement and one per prefetch level: Django's own.
    assert len(statements) == 4 and not permission_statements(statements)


def test_no_field_is_redacted(world, settings):
    settings.REBAC_FIELD_READ_MODE = "redact"
    thread = ScopeThread.objects.with_actor(MEMBER).get(pk=1)
    assert thread.label is None and redacted_fields(thread) == {"label"}
    settings.REBAC_ENABLED = False
    thread = ScopeThread.objects.with_actor(MEMBER).get(pk=1)
    assert thread.label == "one" and redacted_fields(thread) == frozenset()


def test_every_check_allows(world, settings):
    settings.REBAC_ENABLED = False
    local = backend()
    hidden = ObjectRef("scope/thread", "2")
    with CaptureQueriesContext(connection) as captured:
        assert local.check_access(subject=OUTSIDER, action="write", resource=hidden).allowed
        assert local.has_access(subject=OUTSIDER, action="delete", resource=hidden)
        assert local.held(
            subject=OUTSIDER, action="read", resource_type="scope/thread", ids=["1", "2", "9"]
        ) == {"1", "2", "9"}
        assert local.held_many(
            subject=OUTSIDER,
            actions=["read", "write"],
            resource_type="scope/thread",
            ids=["1", "2"],
        ) == {"read": {"1", "2"}, "write": {"1", "2"}}
        assert local.grants_all(subject=OUTSIDER, action="read", resource_type="scope/thread")
        assert ScopeThread.objects.get(pk=2).check_access("delete").allowed
    assert not captured.captured_queries[:-1] or not permission_statements(
        [query["sql"] for query in captured.captured_queries]
    )
    assert sorted(
        local.accessible(subject=OUTSIDER, action="read", resource_type="scope/thread")
    ) == ["1", "2"]
    assert list(ScopeThread._base_manager.filter(local.queryset_filter(
        model=ScopeThread, subject=OUTSIDER, action="read", using="default"
    )).values_list("pk", flat=True).order_by("pk")) == [1, 2]  # fmt: skip


@pytest.mark.parametrize("storage", ["denormalized", "registry"])
@pytest.mark.parametrize("even", [False, True])
def test_reach_switch_prepares_nothing_when_enforcement_is_off(
    world, settings, monkeypatch, storage, even
):
    from django.db.models import Exists, OuterRef

    from rebac import evaluator_scope, permission_expression
    from rebac.compile import read

    settings.REBAC_LOCAL_BACKEND_STORAGE = storage
    settings.REBAC_ENABLED = False
    settings.REBAC_CONSTANT_ARM_REACH = True
    settings.REBAC_EVEN_EXCLUSION_FACTS = even
    settings.REBAC_CHECK_ROW_SCOPE = True

    def unexpected(*args, **kwargs):
        pytest.fail("unenforced reads must not prepare reach answers")

    monkeypatch.setattr(read.CompileProgram, "constant_questions", unexpected)
    monkeypatch.setattr(read, "_constant_target_statement", unexpected)
    monkeypatch.setattr(read, "check", unexpected)
    with evaluator_scope(), CaptureQueriesContext(connection) as captured:
        assert world.check_access(
            subject=OUTSIDER, action="read", resource=ObjectRef("scope/thread", "1")
        ).allowed
        assert list(
            ScopeThread.objects.with_actor(OUTSIDER).order_by("pk").values_list("pk", flat=True)
        ) == [1, 2]
        assert (
            ScopeThread._base_manager.filter(
                Exists(ScopeThread.objects.with_actor(OUTSIDER).filter(pk=OuterRef("pk")))
            ).count()
            == 2
        )
        assert list(
            ScopeThread._base_manager.annotate(
                allowed=permission_expression(ScopeThread, "read", actor=OUTSIDER)
            ).values_list("allowed", flat=True)
        ) == [True, True]
        assert world.held(
            subject=OUTSIDER, action="read", resource_type="scope/thread", ids=["1", "2"]
        ) == {"1", "2"}
        assert world.held_many(
            subject=OUTSIDER, actions=["read"], resource_type="scope/thread", ids=["1", "2"]
        ) == {"read": {"1", "2"}}
        assert sorted(
            world.accessible(subject=OUTSIDER, action="read", resource_type="scope/thread")
        ) == ["1", "2"]
        assert (
            ScopeThread._base_manager.filter(
                world.queryset_filter(
                    model=ScopeThread, subject=OUTSIDER, action="read", using="default"
                )
            ).count()
            == 2
        )
    assert not permission_statements([query["sql"] for query in captured.captured_queries])


def test_every_write_is_allowed_without_an_actor(world, settings):
    settings.REBAC_ENABLED = False
    # Explicit keys: the fixture's rows were written with theirs, past the sequences.
    thread = ScopeThread.objects.create(id=3, label="three")
    message = ScopeMessage.objects.create(id=3, thread=thread)
    message.thread_id = 2
    message.save()
    ScopeThread.objects.filter(pk=1).update(label="renamed")
    ScopeMessage.objects.filter(pk=message.pk).delete()
    thread.delete()
    assert ScopeThread._base_manager.get(pk=1).label == "renamed"


def test_a_guarded_function_runs(world, settings):
    @require_permission("write", resource_arg="thread")
    def rename(thread):
        return "renamed"

    hidden = ScopeThread._base_manager.get(pk=2)
    with actor_context(OUTSIDER), pytest.raises(Exception):  # noqa: B017
        rename(hidden)
    settings.REBAC_ENABLED = False
    assert rename(hidden) == "renamed"


def test_relationships_are_still_stored_and_decide_again_when_enforced(world, settings):
    settings.REBAC_ENABLED = False
    backend().write_relationships(
        [RelationshipTuple(ObjectRef("scope/thread", "2"), "reader", OUTSIDER)]
    )
    assert sorted(ScopeThread.objects.with_actor(OUTSIDER).values_list("pk", flat=True)) == [1, 2]
    settings.REBAC_ENABLED = True
    assert list(ScopeThread.objects.with_actor(OUTSIDER).values_list("pk", flat=True)) == [2]


def test_the_system_check_says_so(settings):
    settings.REBAC_ENABLED = False
    [warning] = check_permissions_enforced()
    assert warning.id == "rebac.W011" and "no permission is checked" in warning.msg


def test_no_read_mechanism_runs_when_nothing_is_enforced(world, settings):
    """The switchable mechanisms (proposal 0020) decide how a permission is read. With none
    enforced, none of them has anything to read."""
    settings.REBAC_STRUCTURAL_PREFETCH = True
    settings.REBAC_ROW_SCOPE = True
    settings.REBAC_BOUNDED_WALK = "decide"
    settings.REBAC_DISPLAY_FIELDS = True
    settings.REBAC_ENABLED = False
    with CaptureQueriesContext(connection) as captured:
        threads = list(
            ScopeThread.objects.with_actor(OUTSIDER)
            .order_by("pk")
            .rebac_prefetch_related("scopemessage_set__scopepart_set")
        )
        parts = list(ScopePart.objects.with_actor(OUTSIDER).rebac_select_related("message__thread"))
        held = backend().held(
            subject=OUTSIDER, action="read", resource_type="scope/part", ids=["1", "2"]
        )
    assert [thread.pk for thread in threads] == [1, 2] and len(parts) == 2 and held == {"1", "2"}
    statements = [query["sql"] for query in captured.captured_queries]
    assert len(statements) == 4 and not permission_statements(statements)
    assert not any("EXISTS" in sql for sql in statements)


def test_rows_still_carry_their_reader(world, settings):
    """Nothing is enforced for the reader, and the reader is still who read the rows: code that
    trusts a prefetched row by its stamp keeps trusting it."""
    settings.REBAC_ENABLED = False
    thread = (
        ScopeThread.objects.with_actor(OUTSIDER)
        .rebac_prefetch_related("scopemessage_set__scopepart_set")
        .get(pk=2)
    )
    [message] = thread.scopemessage_set.all()
    [part] = message.scopepart_set.all()
    assert thread.actor() == message.actor() == part.actor() == OUTSIDER
    joined = (
        ScopePart.objects.with_actor(OUTSIDER).rebac_select_related("message__thread").get(pk=1)
    )
    assert joined.actor() == joined.message.actor() == joined.message.thread.actor() == OUTSIDER
    with actor_context(MEMBER):
        assert ScopeThread.objects.get(pk=2).actor() == MEMBER
    # No reader, no stamp.
    assert ScopeThread.objects.get(pk=2).actor() is None


def test_the_create_preflight_and_the_adapters_allow(world, settings):
    """``check_new``, the MCP tool gate, the DRF permission class and the Django auth backend
    each decide by themselves: none of them may still refuse."""
    from types import SimpleNamespace

    from rebac import PermissionDenied, check_new
    from rebac.backends.auth import RebacBackend
    from rebac.drf import RebacPermission
    from rebac.mcp import rebac_mcp_tool

    @rebac_mcp_tool(resource_type="scope/thread", action="write", resource_id="2")
    def edit(body: str, ctx: object = None) -> str:
        return body

    hidden = ScopeThread._base_manager.get(pk=2)
    request = SimpleNamespace(user=None, method="DELETE", META={})
    view = SimpleNamespace(action="unmapped", queryset=None)
    stranger = SimpleNamespace(is_active=False, is_superuser=False, pk=None)
    new_message = dict(
        subject=OUTSIDER,
        action="create",
        resource_type="scope/message",
        relationships={"thread": [SubjectRef.of("scope/thread", "2")]},
    )

    with pytest.raises(PermissionDenied):
        edit("no actor")
    assert not check_new(**new_message).allowed
    assert not RebacPermission().has_permission(request, view)
    assert not RebacPermission().has_object_permission(request, view, hidden)
    assert not RebacBackend().has_perm(stranger, "testapp.change_scopethread", hidden)

    settings.REBAC_ENABLED = False
    with CaptureQueriesContext(connection) as captured:
        assert edit("no actor") == "no actor"
        with actor_context(OUTSIDER):
            assert edit("an actor that holds nothing") == "an actor that holds nothing"
        assert check_new(**new_message).allowed
        assert RebacPermission().has_permission(request, view)
        assert RebacPermission().has_object_permission(request, view, hidden)
        assert RebacBackend().has_perm(stranger, "testapp.change_scopethread", hidden)
        assert RebacBackend().has_module_perms(stranger, "testapp")
    assert not captured.captured_queries
