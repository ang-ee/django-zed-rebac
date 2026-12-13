"""Opt-in request/check-run consistency, using public decisions and observed SQL."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from contextvars import copy_context
from datetime import timedelta
from io import StringIO

import pytest
from asgiref.sync import sync_to_async
from django.apps import apps
from django.core.management import call_command
from django.db import DatabaseError, connection, connections, models, transaction
from django.db.models import QuerySet
from django.test.utils import CaptureQueriesContext, isolate_apps
from django.utils import timezone

from rebac import (
    Consistency,
    ObjectRef,
    PermissionEvaluator,
    RelationshipTuple,
    SubjectRef,
    app_settings,
    backend,
    current_evaluator,
    evaluator_scope,
    system_context,
    write_relationships,
)
from rebac.backends import reset_backend
from rebac.testing import install_schema
from rebac.types import RelationshipFilter
from spec.app.models import (
    Doc,
    FieldCollection,
    FieldLink,
    Folder,
    Key,
    WriteFolder,
    WriteKeyed,
    WritePost,
)
from spec.databases import close_worker_connections, route_to
from spec.security import security_world
from spec.test_query_consumption import (
    ACTOR,
    ADMISSION_SCHEMA,
    LIVE_ADMISSION_SCHEMA,
    admission_shape,
    assert_admission_batches,
    assert_admission_delivery,
)
from spec.test_query_consumption import (
    admission_world as admission_world,  # re-export the shared pytest fixture
)

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.contract("CONS.evaluator-scope-reuse"),
    pytest.mark.parametrize("admission_world", ["live"], indirect=True),
]


@pytest.fixture
def reuse_world(admission_world, settings):
    settings.REBAC_EVALUATOR_SCOPE_REUSE = True
    return admission_world


def allowed(surface="check", *, actor=ACTOR, id_="10", type_="spec/folder", context=None):
    local = backend()
    if surface == "check":
        evaluator = current_evaluator()
        question = dict(
            subject=actor, action="read", resource=ObjectRef(type_, id_), context=context
        )
        return (
            evaluator.check(local, **question) if evaluator else local.check_access(**question)
        ).allowed
    question = dict(subject=actor, resource_type=type_, ids=[id_], context=context)
    if surface == "held":
        return id_ in local.held(action="read", **question)
    return id_ in local.held_many(actions=["read"], **question)["read"]


def warm_hit(surface="check", **question):
    assert allowed(surface, **question)
    with CaptureQueriesContext(connection) as captured:
        assert allowed(surface, **question)
    assert len(captured) == 0


def test_default_is_off_and_invalid_boolean_is_closed(admission_world, settings):
    assert app_settings.REBAC_EVALUATOR_SCOPE_REUSE is False
    settings.REBAC_EVALUATOR_SCOPE_REUSE = "true"
    assert app_settings.REBAC_EVALUATOR_SCOPE_REUSE is False


@pytest.mark.parametrize("surface", ["check", "held", "held_many"])
@pytest.mark.parametrize("atomic", [False, True])
@pytest.mark.parametrize("enabled", [False, True])
def test_repeated_decisions(reuse_world, settings, surface, atomic, enabled, record_property):
    settings.REBAC_EVALUATOR_SCOPE_REUSE = enabled
    with evaluator_scope(), transaction.atomic() if atomic else nullcontext():
        with CaptureQueriesContext(connection) as first:
            assert allowed(surface)
        with CaptureQueriesContext(connection) as repeated:
            assert allowed(surface)
        assert len(first) > 0
        assert (len(repeated) == 0) is enabled
        record_property("spec.scope_reuse_statements", f"{len(first)} -> {len(repeated)}")


@pytest.mark.parametrize("surface", ["check", "held", "held_many"])
def test_no_scope_no_reuse(reuse_world, surface):
    assert current_evaluator() is None
    assert allowed(surface)
    with CaptureQueriesContext(connection) as repeated:
        assert allowed(surface)
    assert len(repeated) > 0


@pytest.mark.parametrize("shape", ["two", "three", "overlap", "nested"])
def test_sibling_admission_inside_atomic(reuse_world, shape, record_property):
    list(admission_shape(shape))
    with evaluator_scope(), transaction.atomic():
        with CaptureQueriesContext(connection) as captured:
            (root,) = admission_shape(shape)
        assert_admission_delivery(root, shape)
    batches = [("10",)] if shape == "nested" else [("10", "11")]
    if shape == "overlap":
        batches.append(("12",))
    assert_admission_batches(captured, batches, record_property)


@pytest.mark.parametrize("surface", ["check", "held", "held_many"])
def test_library_revoke_and_backing_save(reuse_world, surface):
    with evaluator_scope(), transaction.atomic():
        warm_hit(surface)
        backend().delete_relationship(reuse_world)
        assert not allowed(surface)
        write_relationships([reuse_world])
        warm_hit(surface)
        with system_context(reason="move the backing edge"):
            folder = Folder.objects.get(pk=10)
            folder.parent_id = 21
            folder.save(update_fields=["parent"])
        assert not allowed(surface)
        assert allowed(surface, id_="11")


@pytest.mark.parametrize("boundary", ["manual_savepoint", "nested_atomic", "outer_atomic"])
@pytest.mark.parametrize("surface", ["check", "held", "held_many"])
def test_rolled_back_grant(reuse_world, boundary, surface):
    backend().delete_relationship(reuse_world)
    atomic = transaction.atomic()
    with evaluator_scope():
        with atomic:
            if boundary == "manual_savepoint":
                sid = transaction.savepoint_create()
                write_relationships([reuse_world])
                warm_hit(surface)
                transaction.savepoint_rollback(sid)
                transaction.savepoint_commit(sid)
            elif boundary == "nested_atomic":
                with transaction.atomic():
                    write_relationships([reuse_world])
                    warm_hit(surface)
                    transaction.set_rollback(True)
            else:
                write_relationships([reuse_world])
                warm_hit(surface)
                transaction.set_rollback(True)
            if boundary != "outer_atomic":
                assert not allowed(surface)
        # Reenter the *same* Atomic object without an intervening autocommit
        # read. Its identity alone cannot witness a transaction's lifetime.
        with atomic:
            assert not allowed(surface)


def test_manual_savepoint_rollback_without_library_write(reuse_world):
    with system_context(reason="start with a denied backing"):
        QuerySet(model=Folder).filter(pk=10).update(parent_id=21)
    with evaluator_scope(), transaction.atomic():
        sid = transaction.savepoint_create()
        with system_context(reason="temporary raw backing grant"):
            QuerySet(model=Folder).filter(pk=10).update(parent_id=20)
        warm_hit()
        transaction.savepoint_rollback(sid)
        # No library write or signal runs at rollback to hide a stale grant.
        assert not allowed()
        transaction.savepoint_commit(sid)


def test_manual_transaction_rollback(reuse_world):
    # A plain ORM UPDATE starts the physical SQLite transaction too; no owned
    # model-write atomic block may release a savepoint before BEGIN happens.
    QuerySet(model=Folder).filter(pk=10).update(parent_id=21)
    with evaluator_scope():
        transaction.set_autocommit(False)
        try:
            QuerySet(model=Folder).filter(pk=10).update(parent_id=20)
            warm_hit()
            transaction.rollback()
            assert not allowed()
        finally:
            transaction.rollback()
            transaction.set_autocommit(True)


def test_backing_save_on_another_connection_invalidates(reuse_world):
    wrappers = []

    def move():
        wrappers.append(connections["default"])
        assert current_evaluator() is None
        with system_context(reason="backing save on a worker connection"):
            folder = Folder.objects.get(pk=10)
            folder.parent_id = 21
            folder.save(update_fields=["parent"])

    try:
        with evaluator_scope():
            warm_hit()
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(move).result(timeout=30)
            assert not allowed()
    finally:
        close_worker_connections(wrappers)


@pytest.mark.parametrize("operation", ["update", "bulk_update"])
@pytest.mark.parametrize("atomic", [False, True])
def test_unowned_backing_update_is_stale_until_scope_end(reuse_world, operation, atomic):
    with transaction.atomic() if atomic else nullcontext():
        with evaluator_scope():
            warm_hit()
            with system_context(reason="raw backing update consistency contract"):
                if operation == "update":
                    QuerySet(model=Folder).filter(pk=10).update(parent_id=21)
                else:
                    QuerySet(model=Folder).bulk_update([Folder(pk=10, parent_id=21)], ["parent"])
            # Explicitly promised by this opt-in: a cached grant survives a
            # unowned backing update which emits no model signals.
            warm_hit()
        with evaluator_scope():
            assert not allowed()


@pytest.mark.parametrize("surface", ["check", "held", "held_many"])
def test_expiring_grant_and_time_caveat_stay_fresh(reuse_world, monkeypatch, surface):
    instant = timezone.now()
    deadline = instant + timedelta(seconds=10)
    install_schema(
        "use expiration\n"
        + LIVE_ADMISSION_SCHEMA.replace(
            "relation reader: auth/user", "relation reader: auth/user with expiration"
        )
    )
    backend().delete_relationship(reuse_world)
    write_relationships(
        [RelationshipTuple(reuse_world.resource, "reader", ACTOR, expires_at=deadline)]
    )
    monkeypatch.setattr(timezone, "now", lambda: instant)
    with evaluator_scope(), transaction.atomic():
        assert allowed(surface)
        with CaptureQueriesContext(connection) as repeated:
            assert allowed(surface)
        assert len(repeated) > 0
        instant = deadline + timedelta(seconds=1)
        assert not allowed(surface)

    install_schema(
        "caveat before_deadline(now timestamp, until timestamp) { now < until }\n"
        + LIVE_ADMISSION_SCHEMA.replace(
            "relation reader: auth/user", "relation reader: auth/user with before_deadline"
        )
    )
    backend().delete_relationship(reuse_world)
    write_relationships(
        [
            RelationshipTuple(
                reuse_world.resource,
                "reader",
                ACTOR,
                caveat_name="before_deadline",
                caveat_context={"until": deadline.isoformat()},
            )
        ]
    )
    with evaluator_scope(), transaction.atomic():
        context = {"now": (deadline - timedelta(seconds=1)).isoformat()}
        assert allowed(surface, context=context)
        with CaptureQueriesContext(connection) as repeated:
            assert allowed(surface, context=context)
        assert len(repeated) > 0
        context["now"] = (deadline + timedelta(seconds=1)).isoformat()
        assert not allowed(surface, context=context)
        assert not allowed(surface)  # missing time is not a grant


@pytest.mark.parametrize("operation", ["delete", "remove", "clear", "add"])
def test_backing_row_delete_and_m2m_writes(reuse_world, operation):
    install_schema(
        LIVE_ADMISSION_SCHEMA
        + """
definition spec/fieldcollection {
    relation folder: spec/folder // rebac:field=folders
    permission read = folder->read
    permission write = nil
}
"""
    )
    with system_context(reason="backed m2m fixture"):
        collection = FieldCollection.objects.create(pk=1)
        link = FieldLink.objects.create(collection=collection, folder_id=10)
    question = dict(type_="spec/fieldcollection", id_="1")
    with evaluator_scope(), transaction.atomic():
        warm_hit(**question)
        with system_context(reason="change the backing row"):
            if operation == "delete":
                # This through row owns no tuple, so identity cleanup cannot
                # supply the invalidation the backing-model signal must own.
                link.delete()
            elif operation == "remove":
                collection.folders.remove(10)
            else:
                collection.folders.clear()
        assert not allowed(**question)
        if operation == "add":
            with system_context(reason="restore the backing edge"):
                collection.folders.add(10)
            warm_hit(**question)


def test_actor_scope_and_bounded_entries(reuse_world, settings):
    settings.REBAC_EVALUATOR_CACHE_SIZE = 2
    with evaluator_scope() as evaluator:
        warm_hit()
        assert not allowed(actor=SubjectRef.of("auth/user", "2"))
        assert not allowed("held_many", actor=SubjectRef.of("auth/user", "2"))
        for id_ in ("10", "11", "12"):
            assert allowed(id_=id_)
            assert allowed("held_many", id_=id_)
        assert evaluator.stats()["check_entries"] == 2
        assert evaluator.stats()["visibility_entries"] == 2
        with CaptureQueriesContext(connection) as evicted:
            assert allowed(id_="10")
        assert len(evicted) > 0
        evaluator.invalidate()
        with CaptureQueriesContext(connection) as invalidated:
            assert allowed()
        assert len(invalidated) > 0
    with evaluator_scope():
        with CaptureQueriesContext(connection) as fresh:
            assert allowed()
        assert len(fresh) > 0


def test_explicit_evaluator_cannot_retain_past_scope_end(reuse_world):
    with evaluator_scope() as evaluator:
        warm_hit()
        with evaluator_scope(evaluator):
            warm_hit()
        warm_hit()
    assert evaluator.stats()["check_entries"] == 0
    with system_context(reason="backing change between scopes"):
        QuerySet(model=Folder).filter(pk=10).update(parent_id=21)
    with evaluator_scope(evaluator):
        assert not allowed()


def test_explicit_freshness_still_bypasses_reuse(reuse_world):
    with evaluator_scope() as evaluator:
        warm_hit()
        with system_context(reason="unobserved backing move"):
            QuerySet(model=Folder).filter(pk=10).update(parent_id=21)
        assert allowed()
        assert not evaluator.check(
            backend(),
            subject=ACTOR,
            action="read",
            resource=ObjectRef("spec/folder", "10"),
            consistency=Consistency.FULLY_CONSISTENT,
        ).allowed


def test_stored_schema_reuses_decisions_in_transaction(
    reuse_world, tmp_path, monkeypatch, settings, record_property
):
    source = tmp_path / "permissions.zed"
    source.write_text(LIVE_ADMISSION_SCHEMA)
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    call_command("rebac", "sync", stdout=StringIO(), stderr=StringIO())
    reset_backend()
    backend().schema()
    counts = {}
    for enabled in (False, True):
        settings.REBAC_EVALUATOR_SCOPE_REUSE = enabled
        with evaluator_scope(), transaction.atomic():
            assert allowed()
            with CaptureQueriesContext(connection) as captured:
                assert all(allowed() for _ in range(10))
            counts[enabled] = len(captured)
    # A stored schema still validates its policy revision per transactional
    # operation. The final permission decision itself is reused.
    assert 0 < counts[True] < counts[False]
    record_property("spec.stored_schema_off_statements", counts[False])
    record_property("spec.stored_schema_on_statements", counts[True])


@pytest.mark.second_database
@pytest.mark.django_db(transaction=True, databases=["default", "second"])
@pytest.mark.parametrize("surface", ["check", "held", "held_many"])
def test_database_alias_never_shares(reuse_world, surface):
    with security_world(LIVE_ADMISSION_SCHEMA, using="second"):
        with system_context(reason="second database has no grant"):
            Folder.objects.bulk_create([Folder(pk=20), Folder(pk=10, parent_id=20)])
        # One backend and evaluator, same subject and ids, two databases.
        with route_to("default"), evaluator_scope():
            warm_hit(surface)
            with route_to("second"), CaptureQueriesContext(connections["second"]) as captured:
                assert not allowed(surface)
            assert len(captured) > 0
            warm_hit(surface)


@pytest.mark.parametrize("atomic", [False, True])
def test_check_run_workload(admission_world, settings, atomic, record_property):
    counts = {}
    results = {}
    for enabled in (False, True):
        settings.REBAC_EVALUATOR_SCOPE_REUSE = enabled
        with evaluator_scope(), transaction.atomic() if atomic else nullcontext():
            with CaptureQueriesContext(connection) as captured:
                results[enabled] = [
                    allowed(id_=id_) for _ in range(20) for id_ in ("10", "11", "12")
                ]
            counts[enabled] = len(captured)
    assert results[False] == results[True] == [True] * 60
    assert 0 < counts[True] < counts[False]
    record_property("spec.check_run_checks", 60)
    record_property("spec.check_run_off_statements", counts[False])
    record_property("spec.check_run_on_statements", counts[True])


AUTO_THROUGH_SCHEMA = """
definition auth/user {}
definition writes/folder {
    relation reader: auth/user
    relation blocked: auth/user
    permission read = reader
    permission write = nil
}
definition writes/post {
    relation reader: auth/user
    relation collections: writes/folder // rebac:field=collections
    permission read = collections->read
    permission write = nil
}
"""


@pytest.mark.parametrize("atomic", [False, True])
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize(
    "operation", ["queryset_delete", "instance_delete", "create", "save_insert", "save_move", "add"]
)
def test_review_auto_through_writes(reuse_world, settings, atomic, enabled, operation):
    settings.REBAC_EVALUATOR_SCOPE_REUSE = enabled
    exclusion = operation in {"create", "save_insert", "save_move", "add"}
    install_schema(
        AUTO_THROUGH_SCHEMA.replace(
            "permission read = collections->read",
            "permission read = (reader - collections->blocked)"
            if exclusion
            else "permission read = collections->read",
        )
    )
    with system_context(reason="auto-created through regression fixture"):
        first = WriteFolder.objects.create(pk=1)
        WriteFolder.objects.create(pk=2)
        post = WritePost.objects.create(pk=1)
        if not exclusion:
            post.collections.add(first)
        elif operation == "save_move":
            post.collections.add(2)
    write_relationships(
        [
            RelationshipTuple(ObjectRef("writes/folder", "1"), "reader", ACTOR),
            RelationshipTuple(ObjectRef("writes/folder", "1"), "blocked", ACTOR),
            RelationshipTuple(ObjectRef("writes/post", "1"), "reader", ACTOR),
        ]
    )
    through = WritePost.collections.through
    question = dict(type_="writes/post", id_="1")
    with evaluator_scope(), transaction.atomic() if atomic else nullcontext():
        for surface in ("check", "held_many"):
            if enabled:
                warm_hit(surface, **question)
            else:
                assert allowed(surface, **question)
        with system_context(reason="change auto-created backing through row"):
            if operation == "queryset_delete":
                through.objects.filter(writepost=post).delete()
            elif operation == "instance_delete":
                through.objects.get(writepost=post).delete()
            elif operation == "create":
                through.objects.create(writepost=post, writefolder=first)
            elif operation == "save_insert":
                through(writepost=post, writefolder=first).save()
            elif operation == "save_move":
                row = through.objects.get(writepost=post)
                row.writefolder = first
                row.save(update_fields=["writefolder"])
            else:
                post.collections.add(first)
        assert (
            not backend()
            .check_access(subject=ACTOR, action="read", resource=ObjectRef("writes/post", "1"))
            .allowed
        )
        assert not allowed(**question)
        assert not allowed("held_many", **question)


@pytest.mark.parametrize("operation", ["update", "bulk_update"])
def test_review_owned_backing_updates_invalidate(reuse_world, operation):
    with evaluator_scope():
        warm_hit()
        with system_context(reason="owned backing update"):
            if operation == "update":
                Folder.objects.filter(pk=10).update(parent_id=21)
            else:
                Folder.objects.bulk_update([Folder(pk=10, parent_id=21)], ["parent"])
        assert not allowed()


@pytest.mark.parametrize("consumer", ["copied_context", "task"])
def test_review_closed_scope_cannot_refill_opt_in(reuse_world, consumer):
    wrappers = []

    def body():
        assert current_evaluator() is not None  # the copied slot still exists
        if consumer == "task":
            wrappers.append(connections["default"])
        QuerySet(model=Folder).filter(pk=10).update(parent_id=20)
        assert allowed() and allowed("held_many")
        QuerySet(model=Folder).filter(pk=10).update(parent_id=21)
        with CaptureQueriesContext(connection) as captured:
            assert not allowed()
            assert not allowed("held_many")
        assert len(captured) > 0

    async def run():
        started, resume = asyncio.Event(), asyncio.Event()

        async def worker():
            started.set()
            await resume.wait()
            await sync_to_async(body, thread_sensitive=True)()

        with evaluator_scope():
            task = asyncio.create_task(worker())
            await started.wait()
        resume.set()
        await task

    try:
        if consumer == "task":
            asyncio.run(run())
        else:
            with evaluator_scope():
                context = copy_context()
            context.run(body)
    finally:
        close_worker_connections(wrappers)


def test_review_unscoped_evaluator_does_not_borrow_ambient_lifetime(reuse_world):
    outside = PermissionEvaluator()
    question = dict(subject=ACTOR, action="read", resource=ObjectRef("spec/folder", "10"))
    with evaluator_scope():
        assert outside.check(backend(), **question).allowed
        QuerySet(model=Folder).filter(pk=10).update(parent_id=21)
        assert not outside.check(backend(), **question).allowed


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize("atomic", [False, True])
@pytest.mark.parametrize("surface", ["check", "held_many"])
def test_review_caveats_preserve_default_reuse(
    reuse_world, settings, live, atomic, surface, record_property
):
    install_schema(
        "caveat allowed(flag bool) { flag }\n"
        + (LIVE_ADMISSION_SCHEMA if live else ADMISSION_SCHEMA)
    )
    write_relationships([RelationshipTuple(ObjectRef("spec/folder", "10"), "reader", ACTOR)])
    counts = {}
    for enabled in (False, True):
        settings.REBAC_EVALUATOR_SCOPE_REUSE = enabled
        with evaluator_scope(), transaction.atomic() if atomic else nullcontext():
            assert allowed(surface)
            with CaptureQueriesContext(connection) as captured:
                assert allowed(surface)
            counts[enabled] = len(captured)
    assert counts[True] == counts[False]
    if surface == "check" and not live and not atomic:
        assert counts[True] == 0
    else:
        assert counts[True] > 0
    record_property("spec.review_caveat_statements", repr(counts))


@pytest.fixture
def published_reuse_world(reuse_world, tmp_path, monkeypatch):
    source = tmp_path / "permissions.zed"
    source.write_text(LIVE_ADMISSION_SCHEMA)
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    call_command("rebac", "sync", stdout=StringIO(), stderr=StringIO())
    reset_backend()
    backend().schema()


@pytest.mark.parametrize("publication", ["manual", "stored"])
@pytest.mark.parametrize("operation", ["filtered", "individual"])
def test_review_relationship_write_cost(
    reuse_world, request, settings, publication, operation, record_property
):
    if publication == "stored":
        request.getfixturevalue("published_reuse_world")
    with system_context(reason="relationship write cost fixture"):
        Folder.objects.bulk_create([Folder(pk=pk) for pk in range(100, 150)])
    ids = (20, *range(100, 150)) if operation == "filtered" else (10, 11, 12, 21)
    grants = [RelationshipTuple(ObjectRef("spec/folder", str(pk)), "reader", ACTOR) for pk in ids]
    counts = {}
    for enabled in (False, True):
        settings.REBAC_EVALUATOR_SCOPE_REUSE = enabled
        write_relationships(grants)
        with evaluator_scope():
            assert allowed()
        with CaptureQueriesContext(connection) as captured:
            if operation == "filtered":
                backend().delete_relationships(
                    RelationshipFilter(resource_type="spec/folder", relation="reader")
                )
            else:
                for grant in grants:
                    backend().delete_relationship(grant)
        counts[enabled] = len(captured)
    assert counts[True] == counts[False]
    record_property("spec.review_write_off_statements", counts[False])
    record_property("spec.review_write_on_statements", counts[True])


@pytest.mark.parametrize("atomic", [False, True])
@pytest.mark.parametrize("kind", ["plain", "owned"])
def test_review_non_backing_save_cost(
    published_reuse_world, settings, atomic, kind, record_property
):
    with system_context(reason="unrelated save fixture"):
        row = Key.objects.create() if kind == "plain" else WriteFolder.objects.create()
    counts = {}
    for enabled in (False, True):
        settings.REBAC_EVALUATOR_SCOPE_REUSE = enabled
        with evaluator_scope():
            assert allowed()
        with (
            system_context(reason="unrelated model writes"),
            transaction.atomic() if atomic else nullcontext(),
        ):
            with CaptureQueriesContext(connection) as captured:
                for _ in range(5):
                    row.save()
            counts[enabled] = len(captured)
    assert counts[True] == counts[False]
    if kind == "plain":
        assert counts[True] == 5
    record_property("spec.review_write_off_statements", counts[False])
    record_property("spec.review_write_on_statements", counts[True])


def test_review_unowned_backing_save_and_policy_replacement(reuse_world, settings, record_property):
    # Key has no library save owner; the field backing watches its identity.
    install_schema("""
definition auth/user {}
definition spec/key { permission read = authenticated }
definition writes/keyed {
    relation key: spec/key // rebac:field=set_null
    permission read = key->read
    permission write = nil
}
""")
    key = Key.objects.create(pk=1)
    with system_context(reason="plain backing target fixture"):
        WriteKeyed.objects.create(
            pk=1,
            set_null=key,
            set_default=None,
            set_callable=None,
            set_default_callable=None,
        )
    question = dict(type_="writes/keyed", id_="1")
    with evaluator_scope():
        warm_hit(**question)
        # A plain save must end reuse without a policy revision read.
        with CaptureQueriesContext(connection) as saved:
            key.save()
        with CaptureQueriesContext(connection) as refreshed:
            assert allowed(**question)
        assert len(saved) == 1
        assert len(refreshed) > 0
        with system_context(reason="delete plain backing target"):
            key.delete()
        assert not allowed(**question)
    # Replacing the policy removes its listeners; unrelated writes stay cheap.
    install_schema(LIVE_ADMISSION_SCHEMA)
    key = Key.objects.create(pk=1)
    with evaluator_scope():
        warm_hit()
    with CaptureQueriesContext(connection) as captured:
        key.save()
    assert len(captured) == 1
    record_property("spec.review_backing_plain_save_statements", len(saved))


@pytest.mark.parametrize("atomic", [False, True])
def test_review_constant_witness_shrinks_sql_without_caching_rows(
    reuse_world, settings, atomic, record_property
):
    install_schema("""
definition auth/user {}
definition spec/folder {
    relation viewer: auth/user
    relation parent: spec/folder // rebac:field=parent
    permission read = (viewer + parent->viewer)
    permission write = nil
}
definition spec/doc {
    relation viewer: auth/user
    relation global: spec/folder // rebac:const=1
    permission read = (viewer + global->read)
    permission write = nil
}
""")
    with system_context(reason="constant witness fixture"):
        Folder.objects.bulk_create([Folder(pk=2), Folder(pk=3), Folder(pk=1, parent_id=2)])
    write_relationships(
        [
            RelationshipTuple(ObjectRef("spec/doc", "1"), "viewer", ACTOR),
            RelationshipTuple(ObjectRef("spec/folder", "3"), "viewer", ACTOR),
        ]
    )
    results = {}
    for enabled in (False, True):
        settings.REBAC_EVALUATOR_SCOPE_REUSE = enabled
        with evaluator_scope(), transaction.atomic() if atomic else nullcontext():
            with CaptureQueriesContext(connection) as captured:
                rows = [
                    list(Doc.objects.with_actor(ACTOR).order_by("pk").values_list("pk", flat=True))
                    for _ in range(3)
                ]
        assert rows == [[1], [1], [1]]
        results[enabled] = len(captured), len(captured[-1]["sql"])
    assert results[False][0] == results[True][0]
    if app_settings.REBAC_ROW_SCOPE in (True, "always"):
        # Only the correlated form skips the witness decision on this unbounded fetch.
        assert results[True][1] == results[False][1]
    else:
        assert results[True][1] < results[False][1]
    record_property("spec.review_constant_sql_off", repr(results[False]))
    record_property("spec.review_constant_sql_on", repr(results[True]))


@isolate_apps()
def test_review_connection_error_refuses_reuse(reuse_world):
    class MissingTable(models.Model):
        class Meta:
            app_label = "scope_reuse_probe"
            db_table = "scope_reuse_missing_table"
            managed = False

    QuerySet(model=Folder).filter(pk=10).update(parent_id=21)
    with evaluator_scope():
        with transaction.atomic():
            QuerySet(model=Folder).filter(pk=10).update(parent_id=20)
            warm_hit()
            with pytest.raises(DatabaseError):
                MissingTable.objects.exists()  # Django compiles the failing SQL.
            with CaptureQueriesContext(connection) as captured:
                if connection.vendor == "postgresql":
                    with pytest.raises(DatabaseError):
                        allowed()
                else:
                    assert allowed()  # SQLite can still execute the fresh query.
            assert len(captured) > 0
            transaction.set_rollback(True)
        assert not allowed()
