"""Exact, lockable relationship reads on either native store."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
from datetime import UTC, datetime
from threading import Barrier, Event

import pytest
from django.conf import settings
from django.db import OperationalError, connection, connections, transaction
from django.db.models import QuerySet

from rebac import ObjectRef, RelationshipTuple, SubjectRef, relationship_rows, write_relationships
from rebac.models import (
    RebacResource,
    RelationshipRow,
    RelationshipRows,
    active_relationship_model,
    relationship_layout,
)
from spec.databases import close_worker_connections, route_to
from spec.security import security_world

pytestmark = pytest.mark.contract("SURF.tuple-lookup")
ZED = """
use expiration
caveat active(flag bool) { flag }
definition spec/person { relation member: spec/person }
definition spec/doc {
    relation viewer: spec/person | spec/person#member | spec/person with active | spec/person with expiration
    permission read = viewer
}
"""
PLAIN = RelationshipTuple(ObjectRef("spec/doc", "1"), "viewer", SubjectRef.of("spec/person", "1"))


def test_selector_matches_active_model():
    assert relationship_layout() == settings.SPEC_LAYOUT
    assert (
        active_relationship_model()._meta.label
        == {
            "denormalized": "rebac.Relationship",
            "registry": "rebac.RelationshipRegistry",
        }[relationship_layout()]
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("WRITE.caveated-any-write-path")
def test_exact_tuple_and_stored_metadata(django_assert_num_queries):
    members = replace(PLAIN, subject=SubjectRef.of("spec/person", "1", "member"))
    conditional = replace(
        PLAIN,
        resource=ObjectRef("spec/doc", "2"),
        caveat_name="active",
        caveat_context={"flag": True},
    )
    expired = replace(
        PLAIN, resource=ObjectRef("spec/doc", "3"), expires_at=datetime(2001, 1, 1, tzinfo=UTC)
    )
    with security_world(ZED):
        write_relationships([PLAIN, members, conditional, expired])
        for item in (PLAIN, members):
            (rows,) = relationship_rows([item])
            row = rows.get()
            assert isinstance(row, RelationshipRow)
            assert row.as_tuple() == item
            assert str(row) == str(item)
        for item in (
            replace(conditional, caveat_name="", caveat_context={}),
            replace(PLAIN, caveat_name="active"),
        ):
            (rows,) = relationship_rows([item])
            assert not rows.exists()
        requested = [
            PLAIN,
            members,
            replace(conditional, caveat_context={}),
            replace(expired, expires_at=None),
            PLAIN,
        ]
        with django_assert_num_queries(0):
            batches = relationship_rows(iter(requested))
            assert list(relationship_rows([])) == []
        (rows,) = batches
        assert isinstance(rows, QuerySet) and isinstance(rows, RelationshipRows)
        with django_assert_num_queries(1):
            stored = {item.canonical_key(): item for item in (row.as_tuple() for row in rows)}
        assert len(rows) == 4
        assert stored == {
            item.canonical_key(): item for item in (PLAIN, members, conditional, expired)
        }

        # A TOUCH replaces the caveat on the same identity. Even a queryset
        # built before the change must recheck the exact key at execution.
        (before,) = relationship_rows([PLAIN])
        replacement = replace(PLAIN, caveat_name="active", caveat_context={"flag": False})
        write_relationships([replacement])
        assert list(before) == []
        (after,) = relationship_rows([replacement, PLAIN])
        assert after.get().as_tuple() == replacement


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("IDENT.case-sensitive")
def test_absent_noncanonical_ids_and_caveat_spellings_do_not_match():
    conditional = replace(PLAIN, caveat_name="active", caveat_context={"flag": True})
    with security_world(ZED):
        write_relationships([conditional])
        missing = [
            replace(conditional, resource=ObjectRef("spec/doc", "01")),
            replace(conditional, resource=ObjectRef("spec/doc", "999")),
            replace(conditional, subject=SubjectRef.of("spec/person", "01")),
            *(
                replace(conditional, caveat_name=name)
                for name in ("Active", "áctive", "active ", "")
            ),
        ]
        assert [row for batch in relationship_rows(missing) for row in batch] == []


@pytest.mark.django_db(transaction=True)
def test_stored_wire_identity_is_rechecked_after_key_selection():
    with security_world(ZED):
        write_relationships([PLAIN])
        (batch,) = relationship_rows([PLAIN])
        if relationship_layout() == "registry":
            # A previously resolved primary key cannot vouch for the current
            # wire identity of a registry endpoint.
            RebacResource.objects.filter(resource_type="spec/person", resource_id="1").update(
                resource_id="2"
            )
        else:
            row = active_relationship_model().objects.get()
            row.subject_id = "2"
            row.save(update_fields=["subject_id"])
        assert list(batch) == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("WRITE.touch-lock-order")
def test_binary_lock_order_across_batches():
    # Split the inserts so primary-key order disagrees with both input and wire order.
    items = [replace(PLAIN, resource=ObjectRef("spec/doc", str(pk))) for pk in range(1, 206)]
    items.extend(
        [
            replace(PLAIN, subject=SubjectRef.of("spec/person", "1", "member")),
            replace(PLAIN, subject=SubjectRef.of("spec/person", "2")),
        ]
    )
    expected = sorted(item.canonical_key() for item in items)
    with security_world(ZED):
        write_relationships(items[::2])
        write_relationships(items[1::2])
        with transaction.atomic():
            for requested in (items, reversed(items)):
                groups = [
                    [row.as_tuple().canonical_key() for row in batch.select_for_update()]
                    for batch in relationship_rows(requested)
                ]
                assert [key for group in groups for key in group] == expected
                assert len(groups) >= 2 and all(0 < len(group) <= 200 for group in groups)


@pytest.mark.django_db(transaction=True, databases="__all__")
@pytest.mark.parametrize(
    "using", ["default", pytest.param("second", marks=pytest.mark.second_database)]
)
@pytest.mark.parametrize("stream", [False, True], ids=["list", "iterator"])
def test_lockable_batches_use_their_own_parameter_limit(using, stream):
    items = [replace(PLAIN, resource=ObjectRef("spec/doc", str(pk))) for pk in range(1, 32)]
    with security_world(ZED, using=using):
        write_relationships(items)
        db = connections[using]
        counts = []

        def measure(execute, sql, params, many, context):
            counts.append(len(params or ()))
            return execute(sql, params, many, context)

        with route_to("default"), transaction.atomic(using=using), ExitStack() as stack:
            requested = [*reversed(items), items[0]]
            if db.vendor == "sqlite":
                limit = sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER
                previous = db.connection.setlimit(limit, 35)
                stack.callback(db.connection.setlimit, limit, previous)
            with db.execute_wrapper(measure):
                result = []
                batches = 0
                for rows in relationship_rows(requested, using=using):
                    batches += 1
                    assert rows.db == using
                    locked = rows.select_for_update()
                    if stream:
                        locked = locked.filter(pk__gt=0)
                    result.extend(
                        row.as_tuple()
                        for row in (locked.iterator(chunk_size=2) if stream else locked)
                    )
            assert [item.canonical_key() for item in result] == sorted(
                item.canonical_key() for item in items
            )
            if db.vendor == "sqlite":
                assert batches > 1 and max(counts) <= 35
            else:
                assert batches == 1 and max(counts) <= 65535


@pytest.mark.django_db(transaction=True)
def test_postgresql_locks_only_selected_relationships():
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL row locks")

    other = replace(PLAIN, resource=ObjectRef("spec/doc", "2"))

    def try_lock(item):
        try:
            with transaction.atomic():
                (rows,) = relationship_rows([item])
                return rows.select_for_update(nowait=True).get().as_tuple()
        finally:
            close_worker_connections(connections.all(initialized_only=True))

    def lock_endpoints():
        try:
            with transaction.atomic():
                return set(
                    RebacResource.objects.select_for_update(nowait=True)
                    .filter(resource_id="1")
                    .values_list("resource_type", flat=True)
                )
        finally:
            close_worker_connections(connections.all(initialized_only=True))

    with security_world(ZED), ThreadPoolExecutor(max_workers=1) as pool:
        write_relationships([PLAIN, other])
        with transaction.atomic():
            (batch,) = relationship_rows([PLAIN])
            (locked,) = batch.select_for_update()
            assert locked.as_tuple() == PLAIN
            if relationship_layout() == "registry":
                assert pool.submit(lock_endpoints).result() == {"spec/person", "spec/doc"}
            assert pool.submit(try_lock, other).result() == other
            with pytest.raises(OperationalError) as busy:
                pool.submit(try_lock, PLAIN).result()
            assert busy.value.__cause__.sqlstate == "55P03"
        assert pool.submit(try_lock, PLAIN).result() == PLAIN


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("WRITE.touch-lock-order")
def test_postgresql_lookup_and_touch_lock_overlapping_batches_in_the_same_order():
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL row locks")

    # More than either owner's first batch. Reversing the input would lock
    # opposite ends first if either owner trusted the caller's order.
    items = [replace(PLAIN, subject=SubjectRef.of("spec/person", str(pk))) for pk in range(1, 212)]
    ready = Barrier(2)
    acquired = [Event(), Event()]
    table = active_relationship_model()._meta.db_table

    def compete(index):
        db = connections["default"]

        def meet(execute, sql, params, many, context):
            first = not acquired[index].is_set() and "FOR UPDATE" in sql and table in sql
            if first:
                ready.wait(timeout=10)
            result = execute(sql, params, many, context)
            if first:
                # As in the TOUCH/TOUCH race, allow the other writer to get
                # its first lock if the owners disagree on ordering.
                acquired[index].set()
                acquired[1 - index].wait(timeout=1)
            return result

        try:
            with db.execute_wrapper(meet), transaction.atomic():
                if index:
                    write_relationships(items)
                else:
                    observed = [
                        row.as_tuple().canonical_key()
                        for batch in relationship_rows(reversed(items))
                        for row in batch.select_for_update()
                    ]
                    assert observed == sorted(item.canonical_key() for item in items)
        finally:
            close_worker_connections(connections.all(initialized_only=True))

    with security_world(ZED), ThreadPoolExecutor(max_workers=2) as pool:
        write_relationships(items[1::2])
        write_relationships(items[::2])
        futures = [pool.submit(compete, index) for index in range(2)]
        for future in futures:
            future.result()
        assert all(event.is_set() for event in acquired)
