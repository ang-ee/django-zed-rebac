"""PermissionEvaluator — per-scope cache for ``check_access`` and field visibility.

Solves N+1 permission checks in GraphQL / DRF render paths
by deduping ``(subject, action, resource, context)`` keys across
a single scope (HTTP request, subscription tick, Celery task).

Lifecycle:

  - HTTP: opened by :class:`rebac.middleware.ActorMiddleware` for the
    request lifetime via :func:`evaluator_scope`.
  - GraphQL HTTP: opened per-operation by ``RebacExtension``.
  - GraphQL WS subscription: cleared per emission by ``RebacExtension`` —
    a long-lived WS must not serve cached pre-revocation answers.
  - Celery: explicitly opened by the application inside each task.

Cache key: ``(backend_identity, schema_generation, subject, action, resource, context)``.
The check cache is an LRU bounded by ``REBAC_EVALUATOR_CACHE_SIZE``
(default 10_000). Conditional results are never cached — the missing
caveat params are part of the answer and the next call may supply them.

The scope also remembers, under the same decision-cache rules, whether an
actor holds a permission's constant arms (``rebac.compile.read._constant_witness``),
which only chooses the statement a read runs.

Async-safe via ``ContextVar`` — each ``asyncio.create_task`` and each
Strawberry resolver coroutine inherits the parent's evaluator slot.
``Task.copy_context()`` semantics mean a fresh evaluator opened inside a
task does not leak back to the parent.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Hashable, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from functools import partial
from typing import TYPE_CHECKING, Any

from .schema.cache import SchemaScope, schema_operation
from .types import CheckResult, Consistency, ObjectRef, PermissionResult, SubjectRef, Zookie

if TYPE_CHECKING:  # pragma: no cover
    from django.db import models

    from .backends.local import LocalBackend


def _ctx_key(context: dict[str, Any] | None) -> Hashable | None:
    """Hashable summary of a context dict for cache keying.

    ``None`` and empty dict collapse to the same key so the two common
    no-context call shapes share a slot. Scalar types remain distinct:
    Python's ``True == 1 == 1.0`` does not imply equivalent caveat inputs.
    Complex values bypass caching rather than relying on their equality
    or mutable contents; ``None`` is the bypass sentinel.
    """
    if not context:
        return ()
    if any(
        type(k) is not str or type(v) not in (str, bytes, bool, int, float, type(None))
        for k, v in context.items()
    ):
        return None
    return tuple(sorted((k, type(v), v) for k, v in context.items()))


class _BackendKey:
    """Strong identity key, even for unhashable or value-equal custom backends."""

    __slots__ = ("backend",)

    def __init__(self, backend: LocalBackend) -> None:
        self.backend = backend

    def __hash__(self) -> int:
        return id(self.backend)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _BackendKey) and self.backend is other.backend


def _backend_cache_key(
    backend: LocalBackend, resource_type: str, using: str | None = None
) -> tuple[_BackendKey, Hashable | None] | None:
    # LocalBackend refreshes expired or invalidated schema snapshots before
    # a cached permission answer can be reused, and declines caching for
    # resource types whose evaluation reads live ORM facts.
    value = (
        backend._cache_generation(resource_type)
        if using is None
        else backend._cache_generation(resource_type, using)
    )
    if value is None:
        return None
    return _BackendKey(backend), value


class PermissionEvaluator:
    """Bounded LRU cache for one scope's permission lookups.

    Construct via :func:`evaluator_scope` rather than directly so the
    ContextVar lifecycle is handled correctly. Direct instantiation is
    supported for tests.
    """

    __slots__ = (
        "__weakref__",
        "_check_cache",
        "_constant_reach",
        "_constant_witnesses",
        "_max_size",
        "_profiles",
        "_schema_scope",
        "_visibility_decision_ids",
        "_visibility_decisions",
    )

    def __init__(self, *, max_size: int = 10_000) -> None:
        self._check_cache: OrderedDict[tuple[Any, ...], CheckResult] = OrderedDict()
        # Whether an actor holds a policy's constant arms, by statement, with
        # the decision-cache key it was decided under (``None``: none).
        self._constant_witnesses: OrderedDict[
            Hashable, tuple[bool, tuple[Hashable, ...] | None]
        ] = OrderedDict()
        # Reach validity and the own/inherited choice preceding a reach-only
        # refresh. One raw answer remains in the witness LRU; refreshing it for
        # reach must not refresh an advisory plan choice. None means that no
        # own/inherited consumer has used it. Eviction removes both together.
        self._constant_reach: dict[
            Hashable,
            tuple[tuple[Hashable, ...] | None, tuple[bool, tuple[Hashable, ...] | None] | None],
        ] = {}
        # Field visibility per actor, model, action and row batch; bounded by
        # entries and by the candidate ids they hold together.
        self._visibility_decisions: OrderedDict[tuple[Any, ...], frozenset[str]] = OrderedDict()
        self._visibility_decision_ids = 0
        # The stored relation keys an actor can hold, per backend, database and
        # actor, with the relationship generation it was read at (proposal 0019).
        self._profiles: dict[Hashable, tuple[int, frozenset[tuple[str, str]] | None]] = {}
        self._max_size = max_size
        self._schema_scope = SchemaScope()

    # ----- public API -----

    @schema_operation
    def check(
        self,
        backend: LocalBackend,
        *,
        subject: SubjectRef,
        action: str,
        resource: ObjectRef,
        context: dict[str, Any] | None = None,
        consistency: Consistency | None = None,
        at_zookie: Zookie | None = None,
    ) -> CheckResult:
        """Memoised wrapper for ``backend.check_access(...)``.

        Conditional results bypass the cache: the missing caveat params
        depend on inputs not encoded in the key, so the next call may
        legitimately resolve differently.

        Per-call ``consistency`` / ``at_zookie`` also bypass the cache —
        a stale-tolerant read and a freshness-pinned read against the
        same key are different operations.
        """
        # The alias the answer is decided on is part of what it is kept under,
        # and the backend is asked on that alias: a router that picks a database
        # for each call would otherwise answer from another than the key names.
        asking = getattr(backend, "_asking_on", None)
        alias: str | None = backend._check_alias() if asking is not None else None
        on_alias: Callable[[], AbstractContextManager[None]] = (
            partial(asking, alias) if asking is not None else nullcontext
        )

        def ask(**options: Any) -> CheckResult:
            with on_alias():
                return backend.check_access(
                    subject=subject, action=action, resource=resource, context=context, **options
                )

        context_key = _ctx_key(context)
        if consistency is not None or at_zookie is not None or context_key is None:
            return ask(consistency=consistency, at_zookie=at_zookie)
        with on_alias():
            # Whether an answer may be kept depends on that alias's transaction.
            backend_key = _backend_cache_key(backend, resource.resource_type)
        if backend_key is None:
            return ask()
        key = (*backend_key, alias, str(subject), action, str(resource), context_key)
        if key in self._check_cache:
            self._check_cache.move_to_end(key)
            return self._check_cache[key]
        result = ask()
        if result.result is not PermissionResult.CONDITIONAL_PERMISSION:
            self._store_check(key, result)
        return result

    def invalidate(self) -> None:
        """Drop every cached entry. Used by subscription teardown for
        per-emission scopes that re-enter without re-constructing.
        """
        self._check_cache.clear()
        self._constant_witnesses.clear()
        self._constant_reach.clear()
        self._profiles.clear()
        self._visibility_decisions.clear()
        self._visibility_decision_ids = 0
        self._schema_scope.clear()

    @schema_operation
    def _held_many(
        self,
        backend: LocalBackend,
        *,
        subject: SubjectRef,
        model: type[models.Model],
        resource_type: str,
        actions: Iterable[str],
        ids: Iterable[str],
        using: str,
    ) -> dict[str, set[str]]:
        """Field visibility of a row batch, memoised under the check cache's eligibility.

        A batch is remembered only when the check cache could keep an answer
        for its resource type (no transaction, no live-backed type, no expiring
        tuple), the schema declares no caveat and the batch fits the budget.
        Otherwise it is decided afresh.
        """
        names = tuple(dict.fromkeys(actions))
        candidates = tuple(sorted(set(ids)))
        if not names:
            return {}
        if not candidates:
            return {name: set() for name in names}
        # Eligibility is the transaction state of the alias decided on.
        backend_key = (
            _backend_cache_key(backend, resource_type, using)
            if len(candidates) <= self._max_size
            else None
        )
        if backend_key is None or backend._schema_snapshot().schema.caveats:
            return backend.held_many(
                subject=subject,
                actions=names,
                resource_type=resource_type,
                ids=candidates,
                using=using,
            )
        base_key = (*backend_key, subject, model, resource_type, candidates, using)
        answers: dict[str, set[str]] = {}
        missing: list[str] = []
        for name in names:
            key = (*base_key, name)
            if key in self._visibility_decisions:
                self._visibility_decisions.move_to_end(key)
                answers[name] = set(self._visibility_decisions[key])
            else:
                missing.append(name)
        if missing:
            found = backend.held_many(
                subject=subject,
                actions=missing,
                resource_type=resource_type,
                ids=candidates,
                using=using,
            )
            for name in missing:
                answers[name] = found[name]
                self._visibility_decisions[(*base_key, name)] = frozenset(found[name])
                self._visibility_decision_ids += len(candidates)
            while (
                len(self._visibility_decisions) > self._max_size
                or self._visibility_decision_ids > self._max_size
            ):
                # A key ends with the candidates, the alias and the action.
                oldest, _ = self._visibility_decisions.popitem(last=False)
                self._visibility_decision_ids -= len(oldest[-3])
        return answers

    def _constant_witness_batch(
        self,
        backend: LocalBackend,
        statements: list[tuple[Hashable, tuple[Hashable, ...] | None]],
        decide: Callable[[list[int]], list[bool]],
        *,
        recheck: bool = False,
        advisory: frozenset[int] = frozenset(),
        primary: frozenset[int] = frozenset(),
        reach: Mapping[int, tuple[tuple[Hashable, ...] | None, tuple[Hashable, ...] | None]]
        | None = None,
    ) -> list[bool | None]:
        """Batch missing witnesses, sharing decisions between own and inherited reads.

        ``kept`` is the decision-cache key for every type the witness reads
        (``_backend_cache_key``), or None where nothing may be kept. An own
        positive is re-decided when nothing may be kept, the key changes after
        a library write, or ``recheck`` is set. An own negative serves only at
        the same key; when nothing may be kept it returns None so the ordinary
        statement evaluates every arm. A changed cacheable key is re-decided.

        ``advisory`` inherited answers are retained regardless of ``kept``
        until rechecked or the scope ends. A positive selects a live constant
        recheck, so revocation may deny other target grants even for a fresh
        queryset after a library write. A negative keeps the complete policy.
        An own read can refresh the shared entry: results may depend on read
        order, but inherited staleness only denies, never admits extra rows.

        A positive arm of the ``primary`` own witness makes pending ones redundant.
        Otherwise all pending signatures are decided together. A cached own
        negative is not pending, so inherited probes may need a new statement.
        Signatures include SQL, parameters, actor and database alias; an
        unhashable signature is decided every time.

        ``reach`` supplies separate reuse/retention keys for reach consumers.
        Their positions are separate from own/inherited consumers, even for
        equal signatures. They receive a fresh Boolean even when it cannot be retained.
        A current own answer can supply that same fact; advisory retention alone
        cannot. No reach consumer changes the own or inherited keeping rules.
        """
        reach = reach if reach is not None else {}
        answers: list[bool | None] = [None] * len(statements)
        pending = []
        cacheable = set()
        for index, (statement, kept) in enumerate(statements):
            key = (_BackendKey(backend), statement)
            try:
                found = self._constant_witnesses.get(key)
            except TypeError:
                pending.append(index)
                continue
            cacheable.add(index)
            if found is not None:
                held, at = found
                current = kept is not None and at == kept
                metadata = self._constant_reach.get(key)
                if index in reach:
                    reuse, keep = reach[index]
                    if reuse is not None and (
                        (metadata is not None and metadata[0] == reuse) or current
                    ):
                        answers[index] = held
                        self._constant_witnesses.move_to_end(key)
                        self._constant_reach[key] = (
                            keep,
                            metadata[1] if metadata is not None else found,
                        )
                        continue
                    pending.append(index)
                    continue
                own = metadata[1] if metadata is not None else found
                if own is None and current:
                    # A reach answer can supply an ordinary witness while its
                    # own decision-cache key is current, never merely because
                    # reach's more permissive retention allows it.
                    own = found
                if own is None:
                    pending.append(index)
                    continue
                held, at = own
                current = kept is not None and at == kept
                if metadata is not None:
                    self._constant_reach[key] = (metadata[0], own)
                if index in advisory and not recheck:
                    answers[index] = held
                    self._constant_witnesses.move_to_end(key)
                    continue
                if (held and current and not recheck) or (not held and (current or kept is None)):
                    self._constant_witnesses.move_to_end(key)
                    answers[index] = held if current else None
                    continue
            pending.append(index)
        if any(answers[index] is True for index in primary):
            pending = []
        if pending:
            distinct: list[int] = []
            consumers: dict[int, list[int]] = {}
            for index in pending:
                shared = next(
                    (other for other in distinct if statements[other][0] == statements[index][0]),
                    index,
                )
                if shared == index:
                    distinct.append(index)
                    consumers[index] = []
                consumers[shared].append(index)
            for index, held in zip(distinct, decide(distinct), strict=True):
                group = consumers[index]
                own_index = next((item for item in group if item not in reach), None)
                reach_index = next((item for item in group if item in reach), None)
                statement, kept = statements[index if own_index is None else own_index]
                if index in cacheable:
                    key = (_BackendKey(backend), statement)
                    previous = self._constant_witnesses.get(key)
                    metadata = self._constant_reach.get(key)
                    own = (
                        (held, kept)
                        if own_index is not None
                        else metadata[1]
                        if metadata is not None
                        else previous
                    )
                    self._constant_witnesses[key] = (held, kept)
                    if reach_index is not None:
                        self._constant_reach[key] = (reach[reach_index][1], own)
                    else:
                        self._constant_reach.pop(key, None)
                    self._constant_witnesses.move_to_end(key)
                    while len(self._constant_witnesses) > self._max_size:
                        oldest, _ = self._constant_witnesses.popitem(last=False)
                        self._constant_reach.pop(oldest, None)
                for item in group:
                    answers[item] = (
                        held if item in reach or statements[item][1] is not None or held else None
                    )
        return answers

    # ----- introspection (for tests + debugging) -----

    def stats(self) -> dict[str, int]:
        return {
            "check_entries": len(self._check_cache),
            "constant_witness_entries": len(self._constant_witnesses),
            "visibility_entries": len(self._visibility_decisions),
            "visibility_ids": self._visibility_decision_ids,
            "max_size": self._max_size,
        }

    # ----- internal -----

    def _store_check(self, key: tuple[Any, ...], value: CheckResult) -> None:
        self._check_cache[key] = value
        self._evict_if_full()

    def _evict_if_full(self) -> None:
        while len(self._check_cache) > self._max_size:
            self._check_cache.popitem(last=False)


# ---------- ContextVar machinery ----------


_current_evaluator: ContextVar[PermissionEvaluator | None] = ContextVar(
    "rebac_current_evaluator", default=None
)


def current_evaluator() -> PermissionEvaluator | None:
    """Return the ambient evaluator, or ``None`` if no scope is open.

    A ``None`` return means callers must bypass the cache and go
    straight to the backend — that's the correct behaviour for code
    paths outside any request/task scope (e.g. management commands).
    """
    return _current_evaluator.get()


@contextmanager
def evaluator_scope(
    evaluator: PermissionEvaluator | None = None,
) -> Iterator[PermissionEvaluator]:
    """Open a fresh evaluator scope. Yields the active evaluator.

    Pass ``evaluator`` to install a custom-configured instance (e.g.
    smaller cache for a low-fanout task); omit to construct one with
    the default ``REBAC_EVALUATOR_CACHE_SIZE``.

    Safe across ``await`` — the ContextVar's natural async-task copy
    semantics ensure nested scopes (request → resolver) and parallel
    scopes (two ``asyncio.gather`` coroutines) don't bleed.
    """
    from .conf import app_settings

    if evaluator is None:
        evaluator = PermissionEvaluator(max_size=app_settings.REBAC_EVALUATOR_CACHE_SIZE)
    token = _current_evaluator.set(evaluator)
    evaluator._schema_scope.users += 1
    try:
        yield evaluator
    finally:
        evaluator._schema_scope.users -= 1
        if evaluator._schema_scope.users == 0:
            evaluator._schema_scope.clear()
        try:
            _current_evaluator.reset(token)
        except ValueError:
            # Enter and exit ran in different contexts — e.g. a Strawberry
            # ``on_operation`` extension whose teardown is driven from an
            # ``AsyncExitStack`` while an error unwinds, resuming this generator
            # in a different context than the ``set``. A ContextVar token cannot
            # be reset across contexts; swallow it so cleanup never masks the
            # real error being unwound (the ContextVar is discarded with its
            # context, so nothing leaks).
            pass
