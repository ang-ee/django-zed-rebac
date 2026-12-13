"""Shared audit decision and emission for `PermissionAuditEvent` rows.

`emit()` is the sync public entry; `aemit()` is the async coroutine
sibling. Hooks in the library call them; downstream consumers can call them too — re-exported as
`rebac.emit_audit_event` / `rebac.aemit_audit_event`.
The relationship batch emitter and these emitters share `audit_enabled`.
When the master switch is off, explicit emissions also do nothing.

`defer_to_commit=True` (default) routes the write through
`transaction.on_commit`, so audit rows for grant / revoke flows persist
exactly when the surrounding business transaction does. `defer_to_commit=False`
writes immediately on the current connection; the row remains subject to any
enclosing transaction's commit or rollback.

A refused write is audited, when both audit switches are on, by its owner: every gated write runs inside
`audit_denials()`, which writes the refusal's row (`emit_denial()`) once the
write's own transaction has unwound.

Sync vs async paths
-------------------

- :func:`emit` — sync entry. The immediate-write path runs the ORM
  ``create()`` directly. If a caller reaches it from inside a running
  event loop (a stray ``sudo()`` from async code, third-party callers
  not yet on the async API, etc.) the write is hopped to a short-lived
  worker thread via :func:`_write_now` so Django's
  ``SynchronousOnlyOperation`` guard doesn't fire. That fallback is
  belt-and-braces — the right answer is to call :func:`aemit` from
  async code.
- :func:`aemit` — async entry. The immediate-write path uses
  ``Model.objects.acreate``; the deferred path registers a sync
  on-commit callback (Django's ``transaction.on_commit`` doesn't
  accept coroutines, and at commit time the surrounding code is
  expected to be sync anyway — the deferred row is written when the
  business transaction commits, which is the right semantics for the
  ``defer_to_commit=True`` case).
"""

from __future__ import annotations

import asyncio
import atexit
import logging
import threading
import weakref
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from asgiref.sync import sync_to_async
from django.db import DatabaseError, InterfaceError, router, transaction

from .actors import current_actor
from .conf import app_settings
from .errors import PermissionDenied
from .types import ObjectRef, SubjectRef

if TYPE_CHECKING:
    from django.db.backends.base.base import BaseDatabaseWrapper

    from .managers import _BypassEntry


class AuditConfirmation:
    """Django commit callback confirming one pending bypass audit row."""

    __slots__ = ("_entry",)

    def __init__(self, entry: _BypassEntry) -> None:
        self._entry = entry

    def __call__(self) -> None:
        mark = self._entry._mark
        if mark is not None and mark[3] is self:
            self._entry._mark = (mark[0], mark[1], None, None)


class SaveCheck:
    """A running ``check_save``: the instance it checks, the denial its own
    save met, and the other instances saved meanwhile (their state is restored
    after the rollback)."""

    __slots__ = ("denied", "saved", "target")

    def __init__(self, target: Any) -> None:
        self.target = target
        self.denied: Exception | None = None
        self.saved: list[tuple[Any, Any, bool, str | None]] = []


# Set while ``check_save`` runs ``save()``.  Everything it does is rolled
# back, so a bypass taken meanwhile is neither audited nor marked audited
# (the real save audits it), and no denial is audited.
save_check: ContextVar[SaveCheck | None] = ContextVar("rebac_save_check", default=None)

logger = logging.getLogger(__name__)

# Shared worker pool for sync-DB-write-from-async hops.
#
# A fresh ``threading.Thread`` per audit write would pay Python's
# interpreter-state allocation + a Django connection setup every
# call. The single-worker pool keeps one long-lived thread (and so one
# long-lived Django connection per backend) and amortises both costs.
# ``max_workers=1`` is deliberate — audit emissions are ordered, and
# sqlite only allows one writer at a time anyway. The pool is shut
# down at interpreter exit so daemon-thread tear-down is cooperative
# rather than abrupt.
_FALLBACK_EXECUTOR: ThreadPoolExecutor | None = None


def _get_fallback_executor() -> ThreadPoolExecutor:
    global _FALLBACK_EXECUTOR
    if _FALLBACK_EXECUTOR is None:
        _FALLBACK_EXECUTOR = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="rebac-audit-sync-fallback",
        )
        atexit.register(_shutdown_fallback_executor)
    return _FALLBACK_EXECUTOR


def _shutdown_fallback_executor() -> None:
    global _FALLBACK_EXECUTOR
    if _FALLBACK_EXECUTOR is not None:
        # ``wait=True`` lets any in-flight INSERT finish; we then close
        # the worker's thread-local Django connection on the same
        # thread that opened it.
        try:
            _FALLBACK_EXECUTOR.submit(_close_worker_connections).result(timeout=5)
        except RuntimeError:
            # The interpreter is already tearing down and the stdlib's own
            # ``concurrent.futures`` atexit hook ran first, disabling new work
            # ("cannot schedule new futures after shutdown"). Nothing to do —
            # the process is exiting and the worker connection dies with it.
            pass
        _FALLBACK_EXECUTOR.shutdown(wait=True)
        _FALLBACK_EXECUTOR = None


def _close_worker_connections() -> None:
    """Close the worker thread's Django connections.

    Django's sqlite3 backend deliberately skips closing in-memory
    databases via the wrapper (it preserves data across requests when
    a single shared in-memory DB is in use). The worker thread is
    throwaway at shutdown, so we drop the underlying driver
    connection too. On other backends ``conn.close()`` already nulls
    ``conn.connection`` and the inner block is a no-op.
    """
    from django.db import connections

    for conn in connections.all():
        try:
            conn.close()
        except Exception:
            # Broad on purpose, here and below: at interpreter exit whatever a
            # driver raises on close is logged, and the rest is still closed.
            logger.warning(
                "rebac audit fallback: connection close failed",
                exc_info=True,
            )
        raw = getattr(conn, "connection", None)
        if raw is None:
            continue
        try:
            raw.close()
        except Exception:
            logger.warning(
                "rebac audit fallback: underlying driver close failed",
                exc_info=True,
            )
        conn.connection = None


def audit_enabled(decision: bool | None = None) -> bool:
    """Resolve the master switch once, or carry an owning operation's decision.

    Internal emitters pass their owner's decision so metadata preparation and
    emission cannot disagree. Deferred commit callbacks start a new decision.
    """
    return app_settings.REBAC_AUDIT_ENABLED is True if decision is None else decision


def _row_kwargs(
    *,
    kind: str,
    actor: SubjectRef | None,
    origin: SubjectRef | None,
    target_repr: str,
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
    reason: str,
) -> dict[str, Any]:
    """Build the kwargs dict for a ``PermissionAuditEvent`` row.

    Shared between :func:`emit` and :func:`aemit` so the column set is
    defined exactly once and the two paths can't drift apart.
    """
    origin = origin if origin is not None else current_actor()
    actor_type = actor.subject_type if actor is not None else ""
    actor_id = actor.subject_id if actor is not None else ""
    return {
        "kind": kind,
        "actor_subject_type": actor_type,
        "actor_subject_id": actor_id,
        "actor_subject_relation": actor.optional_relation if actor is not None else "",
        "origin_subject_type": origin.subject_type if origin is not None else "",
        "origin_subject_id": origin.subject_id if origin is not None else "",
        "origin_subject_relation": origin.optional_relation if origin is not None else "",
        "target_repr": target_repr,
        "before": before,
        "after": after,
        "reason": reason,
    }


def _audit_alias(using: str | None = None) -> str:
    """Resolve audit routing; a transactional owner cannot silently override it."""
    from django.core.exceptions import ImproperlyConfigured

    from .models import PermissionAuditEvent

    alias = router.db_for_write(PermissionAuditEvent)
    if using is not None and using != alias:
        raise ImproperlyConfigured(
            f"rebac.E030: audit writes route to {alias!r}, but their transaction uses {using!r}. "
            "Co-locate PermissionAuditEvent with its transactional owners."
        )
    return alias


def emit(
    kind: str,
    *,
    actor: SubjectRef | None = None,
    origin: SubjectRef | None = None,
    target_repr: str = "",
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
    reason: str = "",
    defer_to_commit: bool = True,
    using: str | None = None,
    _auditing: bool | None = None,
) -> None:
    """Emit a `PermissionAuditEvent` (sync).

    Args:
        kind: One of `PermissionAuditEvent.KIND_*` constants.
        actor: The subject the action ran *as*. May be ``None`` for system
            events (e.g. sudo with no ambient actor).
        origin: The ambient subject when the action took effect.
        target_repr: Human-readable target string, e.g.
            ``"drive/file:abc#viewer @ auth/group:eng#member"``.
        before / after: JSON-serialisable diff payloads (optional).
        reason: Free-form reason text (sudo reason, denial reason, ...).
        defer_to_commit: When ``True`` (default), the row is written via
            ``transaction.on_commit`` — i.e. the audit row lands iff the
            surrounding transaction commits (the right semantics for
            grant / revoke audited alongside the relationship rows
            themselves). When ``False``, the row is written immediately —
            the right semantics for ``sudo`` enter (which must persist
            even when not in a transaction) and for permission denials
            (which persist while the would-be save rolls back).

    Async callers should prefer :func:`aemit`. With REBAC_AUDIT_ENABLED=False
    explicit emissions are no-ops too, including callbacks reaching commit.
    """
    if not audit_enabled(_auditing):
        return
    using = _audit_alias(using)
    kwargs = _row_kwargs(
        kind=kind,
        actor=actor,
        origin=origin,
        target_repr=target_repr,
        before=before,
        after=after,
        reason=reason,
    )

    def _write() -> None:
        if defer_to_commit and not audit_enabled():
            return
        # Late import — model loading must not block module import time.
        from .models import PermissionAuditEvent

        PermissionAuditEvent.objects.using(using).create(**kwargs)

    if defer_to_commit:
        # `on_commit` runs the callback immediately when called outside an
        # atomic block — that's the correct behaviour for the immediate-write
        # case the caller could have asked for explicitly.
        transaction.on_commit(_write, using=using)
    else:
        _write_now(_write)


def _bypass_event(
    reason: str, *, actor: SubjectRef | None, auditing: bool | None = None
) -> dict[str, Any] | None:
    """The shared opt-in decision for every library-generated bypass row."""
    if not audit_enabled(auditing) or not app_settings.REBAC_AUDIT_BYPASSES:
        return None
    from .models import PermissionAuditEvent

    return dict(
        kind=PermissionAuditEvent.KIND_SUDO_BYPASS,
        actor=actor,
        origin=current_actor(),
        reason=reason,
        defer_to_commit=False,
        _auditing=True,
    )


def emit_bypass(reason: str, *, actor: SubjectRef | None, auditing: bool | None = None) -> bool:
    """Emit an opted-in bypass row now; report whether it was written."""
    event = _bypass_event(reason, actor=actor, auditing=auditing)
    if event is None:
        return False
    emit(**event)
    return True


def _running() -> tuple[int, int | None]:
    """What the code here runs in: its thread, and its asyncio task if it is in one."""
    try:
        task = asyncio.current_task()
    except RuntimeError:
        # No event loop runs in this thread.
        task = None
    return threading.get_ident(), None if task is None else id(task)


class _Owned:
    """One outermost write owner: the refusals kept for it, in the order met,
    each with the write that kept it, and what opened it."""

    __slots__ = ("open", "opener", "refusals")

    def __init__(self) -> None:
        self.open = True
        self.opener = _running()
        self.refusals: list[tuple[PermissionDenied, _Write]] = []

    def holds_this_write(self) -> bool:
        """Whether a write entered now runs where this owner's write does.

        It does on the thread that opened this owner and, where a task opened
        it, in that task: code that opened it outside any task is still on
        the stack under whatever that thread runs meanwhile. A write that
        only inherited the context (a worker thread, another task) runs on
        its own, on its own connection, and is its own owner. A write is
        never entered under one that has ended (``audit_denials``).
        """
        thread, task = self.opener
        now_thread, now_task = _running()
        return now_thread == thread and task in (None, now_task)


class _Write:
    """One write in progress: an ``audit_denials()`` entered and not yet left.

    ``parent`` is the write still in progress where this one was entered: this
    write was started within it, on its thread and task (it then shares the
    parent's owner) or with a copy of its context (a worker thread, a task: it
    then has an owner of its own). ``recorded`` are the refusals this write
    must not keep again: those kept by a write inside it that shares its
    owner, and those whose row an owner started within it has written. They
    are held weakly, and nothing is left on the refusal: the same instance
    raised by another write is another refusal.
    """

    __slots__ = ("open", "owned", "parent", "recorded")

    def __init__(self, parent: _Write | None) -> None:
        outer: _Owned | None = None if parent is None else parent.owned
        self.open = True
        self.parent = parent
        self.owned: _Owned = outer if outer is not None and outer.holds_this_write() else _Owned()
        self.recorded: list[weakref.ref[PermissionDenied]] = []

    def keep(self, denied: PermissionDenied) -> None:
        """Keep a refusal for this write's owner to record when it ends.

        The writes around this one that share the owner are told now: the
        refusal is on its way out through them.
        """
        if not self.owned.open:
            # The owner ended while this write was suspended inside it (a
            # generator holding it open): this write records its own refusal.
            self.owned = _Owned()
        self.owned.refusals.append((denied, self))
        self._tell(denied, sharing=True)

    def wrote(self, denied: PermissionDenied) -> None:
        """The row of a refusal this write kept is written: tell the writes of
        other owners that this one was started within."""
        self._tell(denied, sharing=False)

    def _tell(self, denied: PermissionDenied, *, sharing: bool) -> None:
        kept = weakref.ref(denied)
        write: _Write | None = self
        while write is not None:
            if write.open and (write.owned is self.owned) is sharing:
                write.recorded.append(kept)
            write = write.parent

    def has_recorded(self, denied: PermissionDenied) -> bool:
        """Whether this is a refusal on its way out of a write inside this one."""
        return any(kept() is denied for kept in self.recorded)


_writing: ContextVar[_Write | None] = ContextVar("rebac_denial_write", default=None)


@contextmanager
def audit_denials() -> Iterator[None]:
    """Own the denial audit of the write inside: one row per refusal, written once.

    A write owner enters this before its transaction. A refusal that passes
    through is kept, and the outermost owner writes its row once its own
    transaction has unwound: no row is written inside a transaction the
    refusal rolls back, and an owner inside another (a save a receiver makes
    during a save, the batches of ``bulk_update``) writes none itself. A
    refusal the caller swallows inside the write is written the same way,
    when the outermost owner ends. The row follows any transaction the caller
    still holds open, and is durable when that commits.

    What is recorded is what the refusal carries (``PermissionDenied.actor``,
    ``action`` and ``resource``), never its message. A refusal that does not
    name all three, as a subject, an action name and an object, is not
    audited: a subclass may use those names for values of its own. Nothing is
    kept inside ``check_save``: a denial there is an answer, not an attempt.

    A refusal is kept once on its way out: a write does not keep one that a
    write inside it has kept, or one whose row a worker it started has
    written. Any other write that raises it records it: writes that follow
    each other or run side by side each leave their row, also when the
    application raises one instance every time. A write that raises again,
    on its own, the instance a write inside it raised cannot be told from
    that refusal passing through, and adds no row.

    A row that cannot be written fails the write only where a refusal is
    already leaving it, as it always has. Where the write was applied, or is
    failing for another reason, the failure is logged and not raised.
    """
    parent = _writing.get()
    while parent is not None and not parent.open:
        # A write that has ended is told nothing more. Linked past, it is not
        # kept by the writes entered in a context that was copied inside it.
        parent = parent.parent
    write = _Write(parent)
    token = _writing.set(write)
    refused = False
    try:
        yield
    except PermissionDenied as denied:
        refused = True
        if (
            not write.has_recorded(denied)
            and audit_enabled()
            and app_settings.REBAC_AUDIT_DENIALS
            and save_check.get() is None
            and isinstance(denied.actor, SubjectRef)
            and isinstance(denied.action, str)
            and isinstance(denied.resource, ObjectRef)
        ):
            write.keep(denied)
        raise
    finally:
        # Closed before the context is restored: whatever the restore does, no
        # write entered later joins this one.
        write.open = False
        write.recorded.clear()
        outermost = parent is None or write.owned is not parent.owned
        if outermost:
            write.owned.open = False
        _writing.reset(token)
        if outermost and write.owned.refusals:
            _write_kept(write.owned.refusals, refused=refused)


def _in_transaction(connection: BaseDatabaseWrapper) -> bool:
    """Whether a transaction is open on the connection: it is inside an atomic
    block, or its autocommit is off (the ``AUTOCOMMIT`` setting,
    ``transaction.set_autocommit(False)``).

    Read from the connection as it is. One that was never opened holds no
    transaction, and is not opened to ask: until it is opened its autocommit
    reads as off, and opening it is refused on a thread that runs an event
    loop.
    """
    return connection.in_atomic_block or (
        connection.connection is not None and not connection.autocommit
    )


def _write_kept(kept: list[tuple[PermissionDenied, _Write]], *, refused: bool) -> None:
    """Write the rows of an owner that has ended; ``refused`` when a refusal is leaving it.

    Nothing is written into a transaction already marked for rollback (the
    refusal left one of Django's own blocks that take no savepoint, inside
    the caller's transaction): no statement runs there, and the row would be
    discarded with it. Where a transaction is open, the caller's, the row is
    inserted under a savepoint, so that an insert that fails leaves that
    transaction usable; in autocommit a failed insert leaves nothing behind,
    and no transaction is opened for it. An insert that fails is raised where
    a refusal is leaving the write, and logged where none is.
    """
    from .models import PermissionAuditEvent

    alias = router.db_for_write(PermissionAuditEvent)
    connection = transaction.get_connection(alias)
    # Popped, not iterated: a refusal's traceback holds its owner's frame.
    while kept:
        denied, write = kept.pop(0)
        if connection.in_atomic_block and connection.needs_rollback:
            continue
        try:
            with transaction.atomic(using=alias) if _in_transaction(connection) else nullcontext():
                emit_denial(denied, auditing=True)
        except DatabaseError, InterfaceError:
            if refused:
                raise
            logger.exception(
                "Denial audit row not written: %s cannot %s %s",
                denied.actor,
                denied.action,
                denied.resource,
            )
        else:
            write.wrote(denied)


@contextmanager
def naming_denial(
    actor: SubjectRef | None, action: str, resource: ObjectRef | None
) -> Iterator[None]:
    """Name a refusal raised inside by a guard that names none.

    A guard shared with reads, or one that refuses a statement for what it
    would write, does not know the write it stops; the write's own gate does.
    Only the library's own refusal is named: a subclass raised from inside a
    guard (by an expression of the application's) is left as it was raised.
    """
    try:
        yield
    except PermissionDenied as denied:
        if (
            type(denied) is PermissionDenied
            and resource is not None
            and denied.action is None
            and denied.resource is None
        ):
            denied.actor, denied.action, denied.resource = actor, action, resource
        raise


def emit_denial(denied: PermissionDenied, *, auditing: bool | None = None) -> None:
    """Write the audit row of a refused write, now.

    Audit kind reuses the relevant grant / revoke kind (a denied write is a
    grant that didn't happen; a denied delete is a revoke that didn't
    happen). The reason text carries the ``denied:`` prefix so consumers
    can distinguish denial from successful writes when querying the trail.
    """
    if not audit_enabled(auditing):
        return
    from .models import PermissionAuditEvent

    actor, action, resource = denied.actor, denied.action, denied.resource
    if action == "delete":
        kind = PermissionAuditEvent.KIND_RELATIONSHIP_REVOKE
    else:
        kind = PermissionAuditEvent.KIND_RELATIONSHIP_GRANT
    emit(
        kind,
        actor=actor,
        origin=current_actor(),
        target_repr=f"{resource}#{action}",
        reason=f"denied: {actor} cannot {action} {resource}",
        defer_to_commit=False,
        _auditing=True,
    )


async def aemit(
    kind: str,
    *,
    actor: SubjectRef | None = None,
    origin: SubjectRef | None = None,
    target_repr: str = "",
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
    reason: str = "",
    defer_to_commit: bool = True,
    using: str | None = None,
    _auditing: bool | None = None,
) -> None:
    """Async sibling of :func:`emit`.

    Use from async views, async middleware, or anywhere with a running
    event loop. ``defer_to_commit=False`` awaits
    ``PermissionAuditEvent.objects.acreate(...)`` directly on the loop;
    ``defer_to_commit=True`` registers a sync on-commit callback (the
    on_commit hook itself is sync, but it fires at transaction-commit
    time, which is also when sync code unwinds — no async/sync mismatch).
    """
    if not audit_enabled(_auditing):
        return
    using = _audit_alias(using)
    kwargs = _row_kwargs(
        kind=kind,
        actor=actor,
        origin=origin,
        target_repr=target_repr,
        before=before,
        after=after,
        reason=reason,
    )

    if defer_to_commit:

        def _write() -> None:
            if not audit_enabled():
                return
            from .models import PermissionAuditEvent

            PermissionAuditEvent.objects.using(using).create(**kwargs)

        # ``transaction.on_commit`` inspects the current thread's
        # connection (atomic block? autocommit?) and either queues the
        # callback or fires it immediately. From an async caller the
        # current thread is the event-loop thread, where sync DB calls
        # are forbidden — so we route the *registration* through
        # asgiref's shared thread. Any ``aatomic`` block opened by the
        # caller lives on that same thread, so the connection state
        # ``on_commit`` sees is consistent, and the eventual ``_write``
        # callback runs in a non-loop context where sync DB calls are
        # legal.
        await sync_to_async(transaction.on_commit, thread_sensitive=True)(_write, using=using)
        return

    from .models import PermissionAuditEvent

    await PermissionAuditEvent.objects.using(using).acreate(**kwargs)


async def aemit_bypass(reason: str, *, actor: SubjectRef | None) -> bool:
    """Async bypass emission with the row shape of :func:`emit_bypass`."""
    event = _bypass_event(reason, actor=actor)
    if event is None:
        return False
    await aemit(**event)
    return True


def _write_now(write_callable: Callable[[], None]) -> None:
    """Run a sync DB write — hopping to a worker thread if a loop is active.

    The ``defer_to_commit=False`` path of :func:`emit` ends here. When
    called from sync code (no running event loop) the write runs inline.
    When called from async code where the caller did NOT migrate to
    :func:`aemit`, Django's ORM would otherwise refuse the call with
    ``SynchronousOnlyOperation``; we submit the write to the shared
    single-worker pool so the loop blocks only on ``Future.result()``
    while a long-lived thread (with a long-lived Django connection)
    performs the INSERT.

    This branch exists as a belt-and-braces safety net for stray sync
    ``sudo()`` reachable from async code; **new async code should call
    :func:`aemit` directly** so the audit row is written via
    ``acreate`` on the event loop with no thread hop.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        write_callable()
        return
    executor = _get_fallback_executor()
    # ``Future.result()`` re-raises any exception from the worker —
    # callers see the same surface as the sync path.
    executor.submit(write_callable).result()
