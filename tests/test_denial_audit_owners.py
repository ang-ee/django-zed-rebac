"""A write that runs on its own records its own refusals.

Nested writes share one audit owner: the outermost writes every row after its
transaction has unwound. Which write is inside which was read from the context
alone, and a context is copied: a receiver that hands work to a thread or a
task hands it the running write's owner too. Work that entered a write of its
own before that write ended, and was refused after, left its refusal with an
owner that had already written its rows. No row was written, where 0.39.0
wrote one.

Here an owner is shared only by a write on the thread that opened it and,
where a task opened it, in that task. The writes below stand for any gated
write: each enters the owner and is refused. The rows are collected instead
of inserted, so nothing reads the database from a second thread.
"""

from __future__ import annotations

import asyncio
import contextvars
import gc
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from asgiref.sync import async_to_sync, sync_to_async
from django.db import DatabaseError

from rebac import ObjectRef, PermissionDenied, SubjectRef, audit

pytestmark = pytest.mark.django_db

ALICE = SubjectRef.of("auth/user", "alice")
POST = ObjectRef("blog/post", "7")


@pytest.fixture
def written(settings, monkeypatch) -> list[PermissionDenied]:
    """The refusals whose row an owner writes, in the order written."""
    settings.REBAC_AUDIT_DENIALS = True
    rows: list[PermissionDenied] = []
    monkeypatch.setattr(audit, "emit_denial", rows.append)
    return rows


def _refusal() -> PermissionDenied:
    return PermissionDenied("refused", actor=ALICE, action="write", resource=POST)


def _refused_write() -> None:
    with audit.audit_denials():
        raise _refusal()


def _caught(write) -> PermissionDenied:
    with pytest.raises(PermissionDenied) as raised:
        write()
    return raised.value


REFUSED_WHEN = ["while the starting write is open", "after it has ended"]


@pytest.mark.parametrize("refused", REFUSED_WHEN)
def test_a_thread_started_inside_a_write_is_its_own_owner(written, refused):
    """The worker takes the starting write's context and enters a write of its
    own while that one is open. Its refusal is written by its own write: at
    once where the starting write is still open, and not lost where that has
    ended."""
    entered, parent_ended = threading.Event(), threading.Event()

    def worker() -> None:
        with audit.audit_denials():
            entered.set()
            if refused == "after it has ended":
                assert parent_ended.wait(5)
            raise _refusal()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with audit.audit_denials():
            working = pool.submit(contextvars.copy_context().run, worker)
            assert entered.wait(5)
            if refused == "while the starting write is open":
                assert written == [working.exception(5)]
        parent_ended.set()
        refusal = _caught(lambda: working.result(5))
    assert written == [refusal]


@pytest.mark.parametrize("refused", REFUSED_WHEN)
def test_a_task_started_inside_a_write_is_its_own_owner(written, refused):
    """The same on one thread: the task is created with the write's context, and
    runs beside the write that created it."""

    async def task(entered: asyncio.Event, parent_ended: asyncio.Event) -> None:
        with audit.audit_denials():
            entered.set()
            if refused == "after it has ended":
                await parent_ended.wait()
            raise _refusal()

    async def parent() -> BaseException | None:
        entered, parent_ended = asyncio.Event(), asyncio.Event()
        with audit.audit_denials():
            started = asyncio.create_task(task(entered, parent_ended))
            await entered.wait()
            if refused == "while the starting write is open":
                await asyncio.wait([started])
                assert written == [started.exception()]
        parent_ended.set()
        await asyncio.wait([started])
        return started.exception()

    refusal = asyncio.run(parent())
    assert isinstance(refusal, PermissionDenied)
    assert written == [refusal]


@pytest.mark.parametrize("through", ["a plain call", "sync_to_async", "asyncio.run"])
def test_a_write_made_on_the_writing_thread_is_inside_the_write(written, through):
    """Nested as before: a refusal caught inside is written when the outer write
    ends, not before. A write the outer one waits for comes back to its thread
    through ``sync_to_async``; a coroutine the outer one runs is a task there."""

    async def back_on_the_thread() -> PermissionDenied:
        return await sync_to_async(_caught)(_refused_write)

    async def in_a_task() -> PermissionDenied:
        return _caught(_refused_write)

    with audit.audit_denials():
        if through == "a plain call":
            refusal = _caught(_refused_write)
        elif through == "sync_to_async":
            refusal = async_to_sync(back_on_the_thread)()
        else:
            refusal = asyncio.run(in_a_task())
        assert written == []
    assert written == [refusal]


def test_a_refusal_written_on_another_thread_is_not_written_again_where_it_arrives(written):
    """A write the outer one waits for on another thread records its own refusal
    there. The refusal then leaves the outer write too: one row, not two."""

    async def on_another_thread() -> None:
        await sync_to_async(_refused_write, thread_sensitive=False)()

    def outer_write() -> None:
        with audit.audit_denials():
            async_to_sync(on_another_thread)()

    refusal = _caught(outer_write)
    assert written == [refusal]


@pytest.mark.parametrize(
    ("thread", "rows"), [("started without the caller's context", 2), ("given a copy of it", 1)]
)
def test_a_write_on_another_thread_is_one_refusal_only_with_the_callers_context(
    written, thread, rows
):
    """A write hands a second write to a thread and waits for it, as a receiver
    calling ``pool.submit(row.save).result()`` does, and the refusal comes back
    through the first. Only the context links the two: with it the refusal is
    recorded once, by the write on the thread. Without it each write records
    the refusal it sees, as 0.39.0 did."""
    with ThreadPoolExecutor(max_workers=1) as pool:
        # The pool's thread is started here, outside any write.
        pool.submit(lambda: None).result(5)

        def outer_write() -> None:
            with audit.audit_denials():
                if thread == "given a copy of it":
                    pool.submit(contextvars.copy_context().run, _refused_write).result(5)
                else:
                    pool.submit(_refused_write).result(5)

        refusal = _caught(outer_write)
    assert written == [refusal] * rows


def test_a_refusal_whose_row_was_not_written_is_recorded_where_it_arrives(written, monkeypatch):
    """A worker's write caught the refusal and ended, and its row could not be
    inserted. The write that started the worker is then refused with it: that
    write is not excused by a row that does not exist."""
    attempts: list[PermissionDenied] = []

    def insert(denied: PermissionDenied) -> None:
        attempts.append(denied)
        if len(attempts) == 1:
            raise DatabaseError("the connection is lost")
        written.append(denied)

    monkeypatch.setattr(audit, "emit_denial", insert)

    def worker() -> PermissionDenied:
        with audit.audit_denials():
            return _caught(_refused_write)

    def outer_write() -> None:
        with audit.audit_denials(), ThreadPoolExecutor(max_workers=1) as pool:
            raise pool.submit(contextvars.copy_context().run, worker).result(5)

    refusal = _caught(outer_write)
    assert attempts == [refusal, refusal]
    assert written == [refusal]


def test_a_write_suspended_inside_one_that_has_ended_records_its_own_refusal(written):
    """A generator holds its write open while the write around it ends. No
    library write does; a refusal met there later is not left with the owner
    that has already written its rows."""

    def suspended():
        with audit.audit_denials():
            yield
            raise _refusal()

    def scenario() -> PermissionDenied:
        with audit.audit_denials():
            held = suspended()
            next(held)
        return _caught(lambda: next(held))

    refusal = contextvars.copy_context().run(scenario)
    assert written == [refusal]


def test_a_write_ended_where_its_context_cannot_be_restored_is_closed(written):
    """The generator is finished from another context, where the variable cannot
    be put back. The write is closed before that fails, so a later write where
    it was entered is its own owner."""

    def suspended():
        with audit.audit_denials():
            yield

    def scenario() -> PermissionDenied:
        held = suspended()
        next(held)
        with pytest.raises(ValueError, match="different Context"):
            contextvars.copy_context().run(held.close)
        return _caught(_refused_write)

    refusal = contextvars.copy_context().run(scenario)
    assert written == [refusal]


def test_a_refusal_caught_under_an_event_loop_is_written_when_the_write_ends(written):
    """The insert runs on the fallback thread there. No savepoint is opened on
    the loop's thread, where the database may not be used."""

    async def write() -> PermissionDenied:
        with audit.audit_denials():
            return _caught(_refused_write)

    refusal = asyncio.run(write())
    assert written == [refusal]


def _live_writes() -> int:
    gc.collect()
    return sum(type(found) is audit._Write for found in gc.get_objects())


def test_writes_entered_in_contexts_copied_inside_earlier_ones_do_not_pile_up():
    """A job that reschedules itself gives each run a copy of the context of the
    write it is in. Each write was started within the one before, which has
    ended: it is not kept. However long the job has run, one write is alive,
    and a refusal at the end is told to no write but its own."""
    before = _live_writes()

    def run_and_reschedule() -> contextvars.Context:
        with audit.audit_denials():
            return contextvars.copy_context()

    context = contextvars.copy_context()
    for _generation in range(500):
        context = context.run(run_and_reschedule)
    assert _live_writes() - before == 1
