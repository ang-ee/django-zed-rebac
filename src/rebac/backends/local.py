"""LocalBackend — permissions compiled to queries, and transactional tuple writes.

Proposed-object evaluation lives in preflight and the shared schema walker.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from itertools import batched
from threading import Lock
from typing import TYPE_CHECKING, Any
from weakref import WeakSet

from django.core.signals import setting_changed
from django.db import models
from django.db.backends.base.base import BaseDatabaseWrapper

from ..errors import SchemaError
from ..evaluator import _counting
from ..field_backing import (
    resolve_field_backing,
)
from ..schema.ast import (
    AttributeBinding,
    ConstBinding,
    Definition,
    FieldBinding,
    LineageBinding,
    Relation,
    Schema,
)
from ..schema.cache import SchemaSnapshot
from ..schema.cache import operation_scope as _schema_operation_scope
from ..schema.cache import schema_operation as _schema_operation
from ..schema.walker import (
    find_relation as _find_relation,
)
from ..schema.walker import (
    subject_allowed_by_relation as _subject_allowed_by_relation,
)
from ..types import (
    CheckItem,
    CheckResult,
    Consistency,
    ObjectRef,
    RelationshipFilter,
    RelationshipTuple,
    SubjectRef,
    WildcardSubject,
    Zookie,
)

if TYPE_CHECKING:
    from ..evaluator import PermissionEvaluator
    from ..rowscope import Origin
    from ..watch import WatchSpec


_backend_registry_lock = Lock()
_db_loaded_backends: WeakSet[LocalBackend] = WeakSet()


@dataclass
class _SchemaFacts:
    """Whole-schema facts memoised per schema generation (see ``_schema_facts``)."""

    generation: int
    live_types: frozenset[str] | None = None
    watched: Mapping[str, WatchSpec] | None = None


_relationship_generation = 0
# The transaction, per database alias, in which this thread wrote relationship
# rows that may still roll back: a fact read from them is not kept (proposal
# 0019). An ``atomic`` transaction is named by its outermost block.
_uncommitted_relationships = threading.local()
_MANUAL_TRANSACTION = object()


class _LoadedSchema(tuple[Schema, datetime | None]):
    """Keep the two-value loader API while retaining the baseline and its overrides."""

    def __new__(
        cls,
        schema: Schema,
        expires_at: datetime | None,
        baseline: Schema,
        overrides: tuple[Any, ...],
    ) -> _LoadedSchema:
        result = super().__new__(cls, (schema, expires_at))
        result.baseline = baseline
        result.overrides = overrides
        return result

    baseline: Schema
    overrides: tuple[Any, ...]


def _enforced_schema_errors(schema: Schema, *, stored: bool = False) -> list[str]:
    """Return contracts the local runtime must reject before evaluation."""
    from ..schema.parser import (
        _caveat_identifier_errors,
        backing_errors,
        builtin_relation_errors,
        subject_relation_errors,
        wildcard_arrow_errors,
    )

    errors = (
        backing_errors(schema)
        + ([] if stored else builtin_relation_errors(schema))
        + subject_relation_errors(schema)
        + wildcard_arrow_errors(schema)
    )
    for caveat in schema.caveats:
        errors.extend(
            _caveat_identifier_errors(
                caveat.name, caveat.expression, {p.name for p in caveat.params}
            )
        )
    return errors


_UNENFORCED = "permissions are not enforced"


def _enforcing() -> bool:
    from ..actors import enforcing

    return enforcing()


def _every_id(resource_type: str, using: str) -> list[str]:
    """Every object of ``resource_type``, as ``accessible`` answers when nothing is enforced.

    The rows of a type that stores rows; for a type whose objects exist only in
    relationships, the ids relationships name as resources.
    """
    from .._id import resource_id_attr
    from ..models import active_relationship_model
    from ..resources import model_for_resource_type, stores_rows

    model = model_for_resource_type(resource_type)
    if model is not None and stores_rows(model):
        keys = (
            model._base_manager.using(using)
            .order_by()
            .values_list(resource_id_attr(model), flat=True)
        )
        return [str(key) for key in keys]
    named: Any = active_relationship_model().objects.using(using)
    rows = (
        named.filter(resource_type=resource_type).order_by().values_list("resource_id", flat=True)
    )
    return sorted({str(value) for value in rows})


def _candidates(ids: Iterable[str]) -> tuple[str, ...]:
    """The candidate ids of ``held``, a ``None`` read as the empty id, as ``ObjectRef`` reads it."""
    return tuple("" if value is None else value for value in ids)


# The alias a public check is decided on while it is asked for a row (``_check_on``).
_asked_on: ContextVar[str | None] = ContextVar("rebac_check_asked_on", default=None)


class LocalBackend:
    """Evaluates permissions as queries over the application's own tables.

    Two entry points read permissions in bulk: ``accessible()`` enumerates the
    ids of a type an actor holds, and ``held()`` checks supplied candidate ids.
    """

    kind = "local"

    def has_access(
        self,
        *,
        subject: SubjectRef,
        action: str,
        resource: ObjectRef,
        context: dict[str, Any] | None = None,
        consistency: Consistency | None = None,
        at_zookie: Zookie | None = None,
    ) -> bool:
        """Boolean shorthand for the three-state permission check."""
        return self.check_access(
            subject=subject,
            action=action,
            resource=resource,
            context=context,
            consistency=consistency,
            at_zookie=at_zookie,
        ).allowed

    @staticmethod
    def _validate_consistency(consistency: Consistency | None, at_zookie: Zookie | None) -> None:
        """Validate read options without filtering away newer relationship rows.

        Local reads use the current state visible to the Django connection.
        Row write timestamps cannot reconstruct historical updates/deletes.
        """
        if consistency is Consistency.AT_EXACT_SNAPSHOT:
            raise ValueError("LocalBackend does not support exact historical snapshots")
        if at_zookie is None:
            return
        if at_zookie.backend != "local":
            raise ValueError(
                f"LocalBackend cannot consume a Zookie from backend "
                f"{at_zookie.backend!r}. Drain or translate the token at "
                f"the boundary where backends switched."
            )
        try:
            int(at_zookie.token)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"LocalBackend Zookie token must be a numeric xid; got {at_zookie.token!r}"
            ) from exc

    def __init__(self) -> None:
        self._schema_lock = Lock()
        # Signals can run while their transaction holds database write locks.
        # They must not wait on a loader that might be waiting on that database.
        self._schema_invalidation_lock = Lock()
        self._schema: Schema | None = None
        self._schema_is_manual = False
        self._manual_revision = ""
        self._schema_snapshots: dict[tuple[str, str], SchemaSnapshot] = {}
        self._schema_loads: dict[tuple[str, str], Future[SchemaSnapshot | None]] = {}
        self._schema_generation = 0
        self._schema_invalidation_generation = 0
        self._schema_facts_memo: dict[int, _SchemaFacts] = {}
        # Counter used as a stable monotonic xid on backends (e.g. SQLite test
        # mode) without `txid_current()`.
        self._xid_counter = 0
        self._last_xid = 0
        with _backend_registry_lock:
            _db_loaded_backends.add(self)

    # ---------- Schema management ----------

    def set_schema(self, schema: Schema) -> None:
        """Install the in-memory schema. Called by the sync command."""
        schema_errors = _enforced_schema_errors(schema)
        if schema_errors:
            raise SchemaError("; ".join(schema_errors))
        from ..schema.serialization import digest

        revision = digest(repr(schema))[:32]
        with self._schema_lock, self._schema_invalidation_lock:
            self._schema = schema
            self._manual_revision = revision
            self._schema_is_manual = True
            self._schema_snapshots.clear()
            self._schema_facts_memo.clear()
            self._schema_generation += 1
        from ..conf import app_settings

        if app_settings.REBAC_EVALUATOR_SCOPE_REUSE:
            from ..signals import connect_tracked_signals

            connect_tracked_signals()

    def schema(self) -> Schema:
        return self._schema_snapshot().schema

    def _manual_schema_revision(self) -> str:
        """The digest of the manual schema; set_schema performs no I/O."""
        with self._schema_lock:
            return self._manual_revision

    def _schema_snapshot(self, known_revision: str | None = None) -> SchemaSnapshot:
        if known_revision is None:
            return self._load_schema_snapshot()
        return self._load_schema_snapshot(known_revision)

    def _load_schema_snapshot(self, known_revision: str | None = None) -> SchemaSnapshot:
        """The schema at the published revision, pinned to the scope that asks.

        ``known_revision`` is a revision the caller has just read on the
        schema's own alias: the first attempt uses it instead of reading it
        again.
        """
        from django.db import connections
        from django.utils import timezone

        from ..evaluator import current_evaluator
        from ..models import SchemaDefinition
        from ..models.generation import SchemaGeneration

        with self._schema_lock:
            if self._schema_is_manual and self._schema is not None:
                return SchemaSnapshot(
                    self._schema,
                    None,
                    self._schema_generation,
                    0,
                    self._manual_revision,
                )
        with self._schema_invalidation_lock:
            invalidation = self._schema_invalidation_generation
        connection = connections[SchemaDefinition.objects.db]
        evaluator = current_evaluator()
        operation = _schema_operation_scope.get()
        # A rollback has no library-owned notification. Transactional pins
        # therefore live for one operation, including reused Atomic blocks.
        scoped = connection.get_autocommit() and not connection.in_atomic_block
        if evaluator is not None and not scoped:
            # A transactional read can see a revision that later rolls back.
            # Refresh the evaluator pin on its next autocommit operation.
            evaluator._schema_scope.snapshots(connection).clear()
        scope = evaluator._schema_scope if evaluator is not None and scoped else operation
        pins = scope.snapshots(connection) if scope is not None else None
        operation_pins = operation.snapshots(connection) if operation is not None else None
        for candidate in (pins, operation_pins):
            snapshot = candidate.get(self) if candidate is not None else None
            if (
                snapshot is not None
                and snapshot.invalidation_generation == invalidation
                and (snapshot.expires_at is None or snapshot.expires_at > timezone.now())
            ):
                return snapshot

        # Database I/O and waiting for another loader happen outside the process
        # lock. An evaluator validates once per scope / transaction boundary;
        # unscoped operations validate on every call.
        for attempt in range(3):
            with self._schema_invalidation_lock:
                invalidation = self._schema_invalidation_generation
            if attempt == 0 and known_revision:
                revision: str | None = known_revision
            else:
                revision = SchemaGeneration.objects.revision(connection.alias)
            if revision is None:
                with self._schema_lock:
                    self._evict_schema_alias(connection.alias)
                loaded = self._load_schema_from_db(connection.alias)
                schema, expires_at = loaded
                snapshot = SchemaSnapshot(
                    schema,
                    expires_at,
                    -1,
                    invalidation,
                    using=connection.alias,
                    baseline=getattr(loaded, "baseline", None),
                    overrides=getattr(loaded, "overrides", ()),
                )
                # Share nested reads for ONE operation, never an evaluator scope
                # or a decision cache. Later operations read all live schema rows.
                if operation_pins is not None:
                    operation_pins[self] = snapshot
                return snapshot
            key = (connection.alias, revision)
            with self._schema_lock:
                snapshot = self._schema_snapshots.get(key)
                if snapshot is not None and (
                    snapshot.expires_at is None or snapshot.expires_at > timezone.now()
                ):
                    pending = None
                    owner = False
                else:
                    pending = self._schema_loads.get(key)
                    owner = pending is None
                    if pending is None:
                        pending = Future()
                        self._schema_loads[key] = pending
            if pending is not None:
                if owner:
                    try:
                        try:
                            loaded = self._load_schema_from_db(connection.alias)
                            schema, expires_at = loaded
                        except SchemaError:
                            if self._read_schema_revision(connection) == revision:
                                raise
                            snapshot = None
                        else:
                            after = SchemaGeneration.objects.revision(connection.alias)
                            snapshot = None
                            if after == revision:
                                with self._schema_lock, self._schema_invalidation_lock:
                                    if invalidation == self._schema_invalidation_generation:
                                        self._evict_schema_alias(connection.alias)
                                        self._schema_generation += 1
                                        snapshot = SchemaSnapshot(
                                            schema,
                                            expires_at,
                                            self._schema_generation,
                                            0,
                                            revision,
                                            connection.alias,
                                            getattr(loaded, "baseline", None),
                                            getattr(loaded, "overrides", ()),
                                        )
                                        self._schema_snapshots[key] = snapshot
                        pending.set_result(snapshot)
                    except BaseException as exc:
                        pending.set_exception(exc)
                        raise
                    finally:
                        with self._schema_lock:
                            self._schema_loads.pop(key, None)
                else:
                    snapshot = pending.result()
            with self._schema_invalidation_lock:
                if invalidation != self._schema_invalidation_generation:
                    continue
            if snapshot is not None:
                pin = snapshot._replace(invalidation_generation=invalidation)
                if pins is not None:
                    pins[self] = pin
                return pin
        # Do not retain the final fallback, but fence its schema with the
        # revision read on both sides of the load. A loader retry miss alone
        # must not deny otherwise stable reads; a changing policy fails closed.
        before = SchemaGeneration.objects.revision(connection.alias)
        loaded = self._load_schema_from_db(connection.alias)
        schema, expires_at = loaded
        final = SchemaGeneration.objects.revision(connection.alias)
        if before != final:
            raise SchemaError("Schema changed throughout loading; retry the permission operation.")
        return SchemaSnapshot(
            schema,
            expires_at,
            -1,
            invalidation,
            revision=final,
            using=connection.alias,
            baseline=getattr(loaded, "baseline", None),
            overrides=getattr(loaded, "overrides", ()),
        )

    def _evict_schema_alias(self, alias: str) -> None:
        """Caller holds _schema_lock; in-flight scope pins own their old trees."""
        for key in list(self._schema_snapshots):
            if key[0] == alias:
                snapshot = self._schema_snapshots.pop(key)
                self._schema_facts_memo.pop(snapshot.generation, None)

    def _read_schema_revision(self, connection: BaseDatabaseWrapper) -> str | None:
        """The published policy revision on the connection's alias."""
        from ..models.generation import SchemaGeneration

        return SchemaGeneration.objects.revision(connection.alias)

    def _cache_generation(
        self,
        resource_type: str,
        using: str | None = None,
        *,
        evaluator: PermissionEvaluator | None = None,
    ) -> tuple[Any, ...] | None:
        """Return a decision generation for ``resource_type``, or ``None`` to bypass caching.

        By default, transactions and live-backed types cannot keep decisions.
        Scope reuse opts both in, keyed by the connections' transaction state;
        expiring relationships and caveated schemas still cannot opt in.
        Expired schema snapshots refresh before a cache key is reused.

        ``using`` is the alias a decision was taken on, when it is not the
        routed one: its transaction participates in eligibility and the key.
        Asked while a check is asked for a row (``_asking_on``), the routed
        alias is that row's.
        """
        from django.db import connections

        from ..conf import app_settings
        from ..evaluator import _IdentityKey, current_evaluator
        from ..models import SchemaDefinition

        evaluator = evaluator if evaluator is not None else current_evaluator()
        reuse = (
            app_settings.REBAC_EVALUATOR_SCOPE_REUSE
            and evaluator is not None
            and evaluator._schema_scope.users > 0
        )
        # Caveats refuse only the extension, never ordinary default reuse.
        # Do not move the default transaction rejection behind a schema read.
        snapshot = self._schema_snapshot() if reuse else None
        if snapshot is not None and snapshot.schema.caveats:
            reuse = False
        candidates = [
            connections[self._check_alias()],
            connections[SchemaDefinition.objects.db],
        ]
        if using is not None:
            candidates.append(connections[using])
        from ..snapshot import covers

        for candidate in candidates:
            if reuse:
                if (
                    candidate.needs_rollback
                    or candidate.closed_in_transaction
                    or candidate.errors_occurred
                ):
                    return None
                continue
            if (
                candidate.in_atomic_block
                or (candidate.connection is not None and not candidate.get_autocommit())
            ) and not covers(candidate.alias):
                # A read snapshot has nothing to roll back: decisions keep inside it.
                return None
        snapshot = snapshot if snapshot is not None else self._schema_snapshot()
        if snapshot.generation == -1 or (snapshot.revision is None and not self._schema_is_manual):
            return None
        live_types = self._schema_facts(snapshot).live_types
        assert live_types is not None
        if resource_type in live_types and not reuse:
            return None
        if any(
            relation.with_expiration
            for definition in snapshot.schema.definitions
            for relation in definition.relations
        ):
            return None
        if reuse:
            # Django replaces run_on_commit on *every* savepoint rollback,
            # including manual savepoints absent from savepoint_ids, and on
            # outer rollback/atomic commit. Identity also distinguishes repeated
            # entries of one atomic() object, even without a read between them.
            # Atomic release changes the stack; manual release commits its work.
            # Hold identities strongly: recycled ids must never revive a grant.
            state = tuple(
                (
                    candidate.alias,
                    _IdentityKey(candidate.connection),
                    (
                        _IdentityKey(candidate.run_on_commit),
                        tuple(_IdentityKey(block) for block in candidate.atomic_blocks),
                        tuple(candidate.savepoint_ids),
                    )
                    if candidate.in_atomic_block or not candidate.get_autocommit()
                    else None,
                )
                for candidate in candidates
            )
            return snapshot.generation, _relationship_generation, state
        return snapshot.generation, _relationship_generation

    def _schema_facts(self, snapshot: SchemaSnapshot) -> _SchemaFacts:
        """Whole-schema facts derived once per schema generation."""
        from ..conf import app_settings
        from ..schema.introspection import live_backed_resource_types
        from ..watch import watched_for

        changed = False
        with self._schema_lock:
            facts = self._schema_facts_memo.get(snapshot.generation)
            if facts is None:
                facts = _SchemaFacts(snapshot.generation)
            if facts.live_types is None:
                facts.live_types = live_backed_resource_types(snapshot.schema)
            if app_settings.REBAC_EVALUATOR_SCOPE_REUSE and facts.watched is None:
                facts.watched = watched_for(snapshot.schema)
                changed = True
            current = (snapshot.generation == self._schema_generation) or any(
                s.generation == snapshot.generation for s in self._schema_snapshots.values()
            )
            if snapshot.generation != -1 and current:
                self._schema_facts_memo[snapshot.generation] = facts
        if changed:
            from ..signals import connect_tracked_signals

            # Register only after validation, before a decision can be retained.
            # Reuse the existing sender owner; never read policy during ready().
            connect_tracked_signals()
        return facts

    def mark_schema_stale(self) -> None:
        """Discard compiled facts and invalidate DB-loaded schema snapshots."""
        # Loaders perform no database I/O under this lock, so a signal holding
        # database write locks can safely evict shared snapshots here.
        from ..conf import app_settings

        with self._schema_lock, self._schema_invalidation_lock:
            self._schema_facts_memo.clear()
            if not self._schema_is_manual:
                self._schema_invalidation_generation += 1
                self._schema_snapshots.clear()
            elif app_settings.REBAC_EVALUATOR_SCOPE_REUSE:
                # If a setting change forgets the watch map, its old decisions
                # must cease to be eligible before listeners are disconnected.
                self._schema_generation += 1
        if app_settings.REBAC_EVALUATOR_SCOPE_REUSE:
            from ..signals import connect_tracked_signals

            connect_tracked_signals()

    def _load_schema_from_db(
        self, using: str, *, overrides: Iterable[Any] | None = None
    ) -> tuple[Schema, datetime | None]:
        from django.utils import timezone

        from ..composition import compose, group_overrides
        from ..models import SchemaOverride
        from ..schema.stored import load_stored_schema

        stored = load_stored_schema(using)
        baseline = stored.schema

        # Tier-2: apply SchemaOverride composition. `compose()` is the
        # single source of determinism (it re-sorts disables by
        # (created_at, pk) per kind), so the loader-side order_by is just
        # cosmetic; we keep it for readable EXPLAIN plans.
        # The effective schema composes only the overrides active now; an
        # expired override must not grant. The compiler, though, reads EVERY
        # override row, expired ones included, from ``overrides``: a timed
        # disable or tighten carries its deadline into the statement and
        # becomes the identity when the statement's clock passes it.
        all_overrides = (
            list(
                SchemaOverride.objects.using(using)
                .select_related("target_ct")
                .order_by("kind", "created_at", "pk")
            )
            if overrides is None
            else list(overrides)
        )
        now = timezone.now()
        selected_overrides = [
            row for row in all_overrides if row.expires_at is None or row.expires_at > now
        ]
        from ..composition import split_stale_overrides

        groups = group_overrides(
            selected_overrides,
            permission_targets=stored.permission_targets,
            caveat_targets=stored.caveat_targets,
        )
        selected_overrides, _stale = split_stale_overrides(
            baseline, selected_overrides, groups=groups
        )
        groups = group_overrides(
            selected_overrides,
            permission_targets=stored.permission_targets,
            caveat_targets=stored.caveat_targets,
        )
        expires_at = min(
            (row.expires_at for row in selected_overrides if row.expires_at is not None),
            default=None,
        )
        effective = compose(baseline, selected_overrides, groups=groups)
        schema_errors = _enforced_schema_errors(effective, stored=True)
        if schema_errors:
            raise SchemaError("; ".join(schema_errors))
        return _LoadedSchema(effective, expires_at, baseline, tuple(all_overrides))

    # ---------- Public API ----------

    @_schema_operation
    def check_access(
        self,
        *,
        subject: SubjectRef,
        action: str,
        resource: ObjectRef,
        context: dict[str, Any] | None = None,
        consistency: Consistency | None = None,
        at_zookie: Zookie | None = None,
    ) -> CheckResult:
        return self._decide_on(
            self._check_alias(),
            subject=subject,
            action=action,
            resource=resource,
            context=context,
            consistency=consistency,
            at_zookie=at_zookie,
        )

    def _check_on(self, using: str, **question: Any) -> CheckResult:
        """``check_access`` decided on ``using``.

        The public check names no alias and is decided where the relationship
        model's reads are routed. A decision about rows of one alias (the rows a
        queryset read, the row a gated write writes) is taken on that alias.
        Where that is the routed alias, the question is the public one.
        """
        from ..models import active_relationship_model

        if using == active_relationship_model().objects.db:
            with self._asking_on(using):
                return self.check_access(**question)
        return self._decide_on(using, **question)

    def _has_on(self, using: str, **question: Any) -> bool:
        """``has_access`` decided on ``using`` (``_check_on``)."""
        from ..models import active_relationship_model

        if using == active_relationship_model().objects.db:
            with self._asking_on(using):
                return self.has_access(**question)
        return self._decide_on(using, **question).allowed

    def _check_alias(self) -> str:
        """The alias a public check is decided on now.

        The one it is being asked on for a row (``_asking_on``), else where the
        relationship model's reads are routed.
        """
        from ..models import active_relationship_model

        return _asked_on.get() or active_relationship_model().objects.db

    @contextmanager
    def _asking_on(self, using: str) -> Iterator[None]:
        """Decide the public checks made inside on ``using``.

        A router can pick a database for each call. A question about a row of
        ``using`` that has been compared with the routed alias is not routed a
        second time, to another database.
        """
        token = _asked_on.set(using)
        try:
            yield
        finally:
            _asked_on.reset(token)

    def _decide_on(
        self,
        using: str,
        *,
        subject: SubjectRef,
        action: str,
        resource: ObjectRef,
        context: dict[str, Any] | None = None,
        consistency: Consistency | None = None,
        at_zookie: Zookie | None = None,
        constraint: bool = False,
    ) -> CheckResult:
        if not _enforcing():
            return CheckResult.has(reason=_UNENFORCED)
        self._validate_consistency(consistency, at_zookie)
        from ..compile.read import check

        return check(
            backend=self,
            resource=resource,
            action=action,
            actor=subject,
            context=context,
            using=using,
            fresh=consistency is not None or at_zookie is not None,
            constraint=constraint,
        )

    def check_bulk_permissions(
        self,
        items: Iterable[CheckItem],
        *,
        consistency: Consistency | None = None,
        at_zookie: Zookie | None = None,
    ) -> list[CheckResult]:
        if not _enforcing():
            return [CheckResult.has(reason=_UNENFORCED) for _item in items]
        self._validate_consistency(consistency, at_zookie)
        from ..compile.read import check_many
        from ..models import active_relationship_model

        return check_many(
            backend=self, items=list(items), using=active_relationship_model().objects.db
        )

    def queryset_filter(
        self,
        *,
        model: type[models.Model],
        subject: SubjectRef,
        action: str,
        using: str,
    ) -> models.Q:
        """The compiled scope of ``model`` rows; no row for a model without a resource type."""
        return self._queryset_filter(
            model=model, subject=subject, action=action, using=using, origin="embedded"
        )

    @_schema_operation
    def _queryset_filter(
        self,
        *,
        model: type[models.Model],
        subject: SubjectRef,
        action: str,
        using: str,
        origin: Origin = "other",
    ) -> models.Q:
        if not _enforcing():
            return models.Q()
        from ..compile.read import scope_q

        return scope_q(
            backend=self, model=model, action=action, actor=subject, using=using, origin=origin
        )

    @_schema_operation
    def permission_expression(
        self,
        *,
        model: type[models.Model],
        subject: SubjectRef,
        action: str,
        using: str,
        identity: models.Expression,
    ) -> models.Expression:
        if not _enforcing():
            return models.Value(True, output_field=models.BooleanField())
        from ..compile.read import scope_expression

        return scope_expression(
            backend=self,
            model=model,
            action=action,
            actor=subject,
            using=using,
            identity=identity,
            origin="other",
        )

    @_schema_operation
    def accessible(
        self,
        *,
        subject: SubjectRef,
        action: str,
        resource_type: str,
        context: dict[str, Any] | None = None,
        consistency: Consistency | None = None,
        at_zookie: Zookie | None = None,
    ) -> Iterable[str]:
        from ..compile.read import accessible_ids
        from ..models import active_relationship_model

        if not _enforcing():
            return _every_id(resource_type, active_relationship_model().objects.db)
        self._validate_consistency(consistency, at_zookie)
        return list(
            accessible_ids(
                backend=self,
                resource_type=resource_type,
                action=action,
                actor=subject,
                using=active_relationship_model().objects.db,
                context=context,
                fresh=consistency is not None or at_zookie is not None,
            )
        )

    def held(
        self,
        *,
        subject: SubjectRef,
        action: str,
        resource_type: str,
        ids: Iterable[str],
        context: dict[str, Any] | None = None,
        using: str | None = None,
    ) -> set[str]:
        """The candidate ids on which the subject holds the action."""
        return self._held(
            subject=subject,
            action=action,
            resource_type=resource_type,
            ids=ids,
            context=context,
            using=using,
            origin="candidates",
        )

    @_schema_operation
    def _held(
        self,
        *,
        subject: SubjectRef,
        action: str,
        resource_type: str,
        ids: Iterable[str],
        context: dict[str, Any] | None = None,
        using: str | None = None,
        origin: Origin = "other",
    ) -> set[str]:
        from .. import walk
        from ..compile.read import held
        from ..models import active_relationship_model

        ids = _candidates(ids)
        if not _enforcing():
            return {value for value in ids if value}
        alias = using or active_relationship_model().objects.db
        from ..conf import app_settings

        if app_settings.REBAC_EVALUATOR_SCOPE_REUSE and context is None:
            from ..evaluator import current_evaluator

            if current_evaluator() is not None:
                return self._held_many(
                    subject=subject,
                    actions=(action,),
                    resource_type=resource_type,
                    ids=ids,
                    using=alias,
                    origin=origin,
                )[action]
        settled: set[str] = set()
        if walk.enabled():
            # What small lookups on the named rows answer; the compiled statement decides the rest.
            ids = tuple(dict.fromkeys(ids))
            settled, answered = walk.decided(
                backend=self,
                origin=origin,
                resource_type=resource_type,
                action=action,
                actor=subject,
                ids=ids,
                using=alias,
                context=context,
            )
            if answered and (counts := _counting(alias)):
                counts._no_scope[resource_type, action, origin, "walk"] += 1
            ids = tuple(value for value in ids if value not in answered)
            if not ids:
                return settled
        return settled | held(
            backend=self,
            origin=origin,
            resource_type=resource_type,
            action=action,
            actor=subject,
            ids=ids,
            using=alias,
            context=context,
        )

    def held_many(
        self,
        *,
        subject: SubjectRef,
        actions: Iterable[str],
        resource_type: str,
        ids: Iterable[str],
        context: dict[str, Any] | None = None,
        using: str | None = None,
    ) -> dict[str, set[str]]:
        """The held candidate ids per action, equal permissions decided once."""
        return self._held_many(
            subject=subject,
            actions=actions,
            resource_type=resource_type,
            ids=ids,
            context=context,
            using=using,
            origin="candidates",
        )

    @_schema_operation
    def _held_many(
        self,
        *,
        subject: SubjectRef,
        actions: Iterable[str],
        resource_type: str,
        ids: Iterable[str],
        context: dict[str, Any] | None = None,
        using: str | None = None,
        origin: Origin = "other",
    ) -> dict[str, set[str]]:
        from .. import walk
        from ..compile.read import held_many
        from ..models import active_relationship_model

        # An unordered request must choose the same first representative of
        # equal permissions, before either the evaluator or the walk sees it.
        if isinstance(actions, (set, frozenset)):
            actions = sorted(actions)
        ids = _candidates(ids)
        if not _enforcing():
            if isinstance(actions, str):
                raise TypeError("actions must be an iterable of names, not a bare string")
            candidates = {value for value in ids if value}
            return {name: set(candidates) for name in dict.fromkeys(actions)}
        alias = using or active_relationship_model().objects.db
        if isinstance(actions, str):
            raise TypeError("actions must be an iterable of names, not a bare string")

        def decide(actions: Iterable[str], ids: Iterable[str]) -> dict[str, set[str]]:
            names = tuple(dict.fromkeys(actions))
            answers: dict[str, set[str]] = {}
            if walk.enabled() and names:
                # As ``held``: the walk's answers first, the compiled statement for what is open.
                ids = tuple(dict.fromkeys(ids))
                walked = walk.decided_many(
                    backend=self,
                    origin=origin,
                    resource_type=resource_type,
                    actions=names,
                    actor=subject,
                    ids=ids,
                    using=alias,
                    context=context,
                )
                answers = {name: set(walked[name][0]) for name in names}
                if counts := _counting(alias):
                    for name in names:
                        if walked[name][1]:
                            counts._no_scope[resource_type, name, origin, "walk"] += 1
                open_ids = {
                    value for name in names for value in ids if value not in walked[name][1]
                }
                names = tuple(name for name in names if not open_ids <= walked[name][1])
                ids = tuple(value for value in ids if value in open_ids)
                if not names:
                    return answers
            found = held_many(
                backend=self,
                origin=origin,
                resource_type=resource_type,
                actions=names,
                actor=subject,
                ids=ids,
                using=alias,
                context=context,
            )
            for name, held_ids in found.items():
                answers[name] = answers.get(name, set()) | held_ids
            return answers

        from ..conf import app_settings

        if app_settings.REBAC_EVALUATOR_SCOPE_REUSE and context is None:
            from ..evaluator import current_evaluator
            from ..resources import model_for_resource_type

            evaluator = current_evaluator()
            model = model_for_resource_type(resource_type)
            if evaluator is not None and model is not None:
                return evaluator._held_many(
                    self,
                    origin=origin,
                    subject=subject,
                    model=model,
                    resource_type=resource_type,
                    actions=actions,
                    ids=ids,
                    using=alias,
                    decide=decide,
                )
        return decide(actions, ids)

    @_schema_operation
    def grants_all(
        self,
        *,
        subject: SubjectRef,
        action: str,
        resource_type: str,
        context: dict[str, Any] | None = None,
        using: str | None = None,
    ) -> bool:
        """Whether the actor holds the action on every object of the type.

        ``using`` is the database whose rows are asked about; without one the
        question goes where the relationship model's reads are routed.
        """
        if not _enforcing():
            return True
        from ..compile.read import grants_all
        from ..models import active_relationship_model

        return grants_all(
            backend=self,
            resource_type=resource_type,
            action=action,
            actor=subject,
            using=using or active_relationship_model().objects.db,
            context=context,
        )

    @_schema_operation
    def lookup_subjects(
        self,
        *,
        resource: ObjectRef,
        action: str,
        subject_type: str,
        context: dict[str, Any] | None = None,
        consistency: Consistency | None = None,
        at_zookie: Zookie | None = None,
    ) -> Iterable[SubjectRef | WildcardSubject]:
        from ..compile.read import lookup_subjects
        from ..models import active_relationship_model

        self._validate_consistency(consistency, at_zookie)
        return lookup_subjects(
            backend=self,
            resource=resource,
            action=action,
            subject_type=subject_type,
            using=active_relationship_model().objects.db,
            context=context,
        )

    @_schema_operation
    def write_relationships(
        self,
        writes: Iterable[RelationshipTuple],
        *,
        _before: dict[tuple[str, ...], dict[str, Any]] | None = None,
        _resolved_refs: dict[tuple[str, str], int] | None = None,
    ) -> Zookie:
        from django.db import connections, router, transaction

        from .._storage import guard_relationship_write
        from ..models import active_relationship_model
        from ..models.relationship import RelationshipRegistry
        from ..models.resource import RebacResource
        from ..relationships import _identity, _identity_order, _metadata

        RelationshipModel = active_relationship_model()

        rows = sorted(writes, key=_identity_order)
        using = router.db_for_write(RelationshipModel)
        if rows:
            guard_relationship_write(using)
        max_xid = 0
        with transaction.atomic(using=using):
            schema = self._write_schema(using)
            identities = set()
            codecs: dict[tuple[str, str], Any] = {}
            for tup in rows:
                self._validate_relationship_tuple(tup, schema=schema, using=using, codecs=codecs)
                identity = (tup.resource, tup.relation, tup.subject)
                if identity in identities:
                    raise ValueError(f"Duplicate relationship identity in batch: {identity}")
                identities.add(identity)
            manager = RelationshipModel.objects.get_queryset().using(using).select_related(None)
            # Lock every existing identity before inserting anything, including
            # registry endpoints. A concurrent batch may insert an earlier new
            # tuple while we wait; the per-tuple probes below must read it anew.
            locked_keys: dict[tuple[str, ...], int] = {}
            if connections[using].features.has_select_for_update:
                known = manager._identity_refs(rows)
                for batch in batched(rows, min(100, manager._snapshot_batch_size()), strict=False):
                    locked_keys.update(manager._lock_identities(batch, known))
            ids: dict[tuple[str, str], int] = {}
            if RelationshipModel is RelationshipRegistry:
                ids = RebacResource.upsert_refs_bulk(
                    sorted(
                        {(tup.resource.resource_type, tup.resource.resource_id) for tup in rows}
                        | {(tup.subject.subject_type, tup.subject.subject_id) for tup in rows}
                    ),
                    using=using,
                )
            if _resolved_refs is not None:
                _resolved_refs.update(ids)
            lock = manager._identity_lock(manager._identity_key(rows[0], ids)) if rows else None
            for tup in rows:
                xid = self._next_xid()
                max_xid = max(max_xid, xid)
                key = manager._identity_key(tup, ids)
                assert lock is not None
                known_pk = locked_keys.get(tuple(_identity(tup).values())) if locked_keys else None
                existing = lock(key, known_pk)
                if _before is not None and existing is not None:
                    _before[tuple(_identity(tup).values())] = _metadata(existing)
                row = existing if existing is not None else RelationshipModel(**key)
                row.caveat_name = tup.caveat_name
                row.caveat_context = tup.caveat_context or None
                row.expires_at = tup.expires_at
                row.written_at_xid = xid
                # Call Model.save directly so consumer pre/post_save handlers run
                # without opening a savepoint per row.
                models.Model.save(
                    row,
                    using=using,
                    force_insert=existing is None,
                    update_fields=(
                        ["caveat_name", "caveat_context", "expires_at", "written_at_xid"]
                        if existing is not None
                        else None
                    ),
                )
        # Zookie token == the maximum xid actually written in the batch,
        # so the token witnesses every row written by this batch. Newer
        # relationship rows remain visible to reads carrying this token.
        # An empty batch returns a token for the current local clock.
        if max_xid == 0:
            return self._zookie()
        mark_relationships_changed()
        return Zookie(self.kind, str(max(max_xid, self._last_xid)))

    def delete_relationships(self, filter_: RelationshipFilter) -> Zookie:
        return self._delete_relationships(filter_, lambda rows: rows.delete())

    @_schema_operation
    def _delete_relationships(
        self, filter_: RelationshipFilter, delete: Callable[[models.QuerySet[Any]], Any]
    ) -> Zookie:
        from django.db import router, transaction

        from ..models import active_relationship_model

        RelationshipModel = active_relationship_model()
        using = router.db_for_write(RelationshipModel)
        with transaction.atomic(using=using):
            schema = self._write_schema(using)
            backed = self._backed_relation_for_filter(
                filter_.resource_type, filter_.resource_id, filter_.relation, schema=schema
            )
            if backed is not None:
                resource_type, relation = backed
                raise self._backed_write_error(resource_type, relation, schema=schema)
            delete(
                RelationshipModel.objects.get_queryset()
                .using(using)
                ._identity_filter(filter_.lookups())
            )
        mark_relationships_changed()
        return self._zookie()

    def delete_relationship(self, tuple_: RelationshipTuple) -> Zookie:
        return self._delete_relationship(tuple_, lambda rows: rows.delete())

    @_schema_operation
    def _delete_relationship(
        self, tuple_: RelationshipTuple, delete: Callable[[models.QuerySet[Any]], Any]
    ) -> Zookie:
        # Exact identity delete, equivalent to SpiceDB OPERATION_DELETE.
        # Caveat metadata does not participate in identity.
        from django.db import router, transaction

        from ..models import active_relationship_model

        RelationshipModel = active_relationship_model()
        using = router.db_for_write(RelationshipModel)
        with transaction.atomic(using=using):
            schema = self._write_schema(using)
            definition = schema.get_definition(tuple_.resource.resource_type)
            if definition is not None:
                relation = _find_relation(definition, tuple_.relation)
                if relation is not None and relation.has_backing(tuple_.resource.resource_id):
                    raise self._backed_write_error(
                        tuple_.resource.resource_type, relation, schema=schema
                    )
            delete(
                RelationshipModel.objects.get_queryset().using(using)._matching_identities([tuple_])
            )
        mark_relationships_changed()
        return self._zookie()

    # ---------- helpers ----------

    def _next_xid(self) -> int:
        self._xid_counter += 1
        self._last_xid = max(int(time.time_ns()) + self._xid_counter, self._last_xid + 1)
        return self._last_xid

    def _zookie(self) -> Zookie:
        return Zookie(self.kind, str(self._next_xid()))

    def _write_schema(self, using: str) -> Schema:
        """The effective policy a relationship write is validated against."""
        del using
        return self._schema_snapshot().schema

    def _validate_relationship_tuple(
        self,
        tup: RelationshipTuple,
        *,
        schema: Schema,
        using: str,
        codecs: dict[tuple[str, str], Any],
    ) -> None:
        from django.conf import settings
        from django.utils import timezone

        from ..clock import time_max, time_min
        from ..codec import identity_codec
        from ..resources import model_for_resource_type, model_for_subject_type

        if not tup.resource.resource_id:
            raise ValueError("Resource IDs cannot be empty.")
        if tup.resource.resource_id == "*":
            raise ValueError("'*' is reserved for wildcard subjects, not resource IDs.")
        if not tup.subject.subject_id:
            raise ValueError("Subject IDs cannot be empty.")
        # Resolve model mappings once per distinct type in the batch, not per tuple.
        for side, type_, id_ in (
            ("resource", tup.resource.resource_type, tup.resource.resource_id),
            ("subject", tup.subject.subject_type, tup.subject.subject_id),
        ):
            if side == "subject" and id_ == "*":
                continue
            key = (side, type_)
            if key not in codecs:
                if side == "resource":
                    model = model_for_resource_type(type_)
                    codecs[key] = identity_codec(model) if model is not None else None
                else:
                    mapping = model_for_subject_type(type_)
                    codecs[key] = identity_codec(*mapping) if mapping is not None else None
            codec = codecs[key]
            if codec is not None and not codec.is_canonical(id_, using=using):
                raise ValueError(f"Non-canonical {side} ID: {id_!r}")
        expires_at = tup.expires_at
        if expires_at is not None:
            if (
                not isinstance(expires_at, datetime)
                or timezone.is_aware(expires_at) != settings.USE_TZ
            ):
                raise ValueError(
                    "Relationship expiration must follow the project's USE_TZ setting."
                )
            if not time_min() < expires_at < time_max():
                raise ValueError(
                    "Relationship expiration must be strictly between TIME_MIN and TIME_MAX."
                )
        definition = schema.get_definition(tup.resource.resource_type)
        if definition is None:
            raise ValueError(f"unknown resource type: {tup.resource.resource_type}")
        relation = _find_relation(definition, tup.relation)
        if relation is None:
            raise ValueError(f"unknown relation: {tup.resource.resource_type}#{tup.relation}")
        if relation.has_backing(tup.resource.resource_id):
            raise self._backed_write_error(tup.resource.resource_type, relation, schema=schema)
        if tup.subject.optional_relation:
            subject_definition = schema.get_definition(tup.subject.subject_type)
            if (
                subject_definition is not None
                and _find_relation(subject_definition, tup.subject.optional_relation) is None
            ):
                raise ValueError(
                    f"subject {tup.subject} does not name a declared relation; "
                    "relationship subjects cannot reference permissions. Migrate the "
                    "schema to a direct object relation and use an arrow to compute "
                    "the target permission"
                )
        if not _subject_allowed_by_relation(relation, tup.subject):
            raise ValueError(
                f"subject {tup.subject} is not allowed for "
                f"{tup.resource.resource_type}#{tup.relation}"
            )
        if not _subject_allowed_by_relation(relation, tup.subject, caveat_name=tup.caveat_name):
            raise ValueError(
                f"caveat {tup.caveat_name!r} is not allowed for subject {tup.subject} on "
                f"{tup.resource.resource_type}#{tup.relation}"
            )
        if tup.caveat_name and schema.get_caveat(tup.caveat_name) is None:
            raise ValueError(f"unknown caveat: {tup.caveat_name}")
        if tup.expires_at is not None and not relation.with_expiration:
            raise ValueError(
                f"expiration is not allowed for {tup.resource.resource_type}#{tup.relation}"
            )

    def _backed_write_error(
        self, resource_type: str, relation: Relation, *, schema: Schema
    ) -> SchemaError:
        if isinstance(relation.backing, ConstBinding):
            return SchemaError(
                f"relation `{relation.name}` on `{resource_type}` is const-backed "
                f"(rebac:const={relation.backing.target_id}); it is synthetic and holds no tuples"
            )
        if isinstance(relation.backing, AttributeBinding):
            return SchemaError(
                f"relation `{relation.name}` on `{resource_type}` is "
                f"attribute-backed; set the subject model's "
                f"`{relation.backing.field}` field instead"
            )
        if isinstance(relation.backing, LineageBinding):
            return SchemaError(
                f"relation `{relation.name}` on `{resource_type}` is lineage-backed; "
                f"it is read from the `{relation.backing.path}` path column, which the "
                "hierarchy maintains"
            )
        model_hint = resource_type
        field_hint = (
            relation.backing.path if isinstance(relation.backing, FieldBinding) else relation.name
        )
        definition = schema.get_definition(resource_type)
        if definition is not None:
            arms = resolve_field_backing(definition, relation)
            if arms:
                # All arms name the same source field; report it once.
                field_backing = arms[0]
                model_hint = field_backing.source_model.__name__
                field_hint = (
                    field_backing.generic.name
                    if field_backing.generic is not None
                    else field_backing.field.name
                )
        return SchemaError(
            f"relation `{relation.name}` on `{resource_type}` is field-backed; "
            f"set `{model_hint}.{field_hint}` instead"
        )

    def _backed_relation_for_filter(
        self,
        resource_type: str,
        resource_id: str,
        relation_name: str,
        *,
        schema: Schema,
    ) -> tuple[str, Relation] | None:
        if not relation_name:
            return None
        definitions: list[Definition] = []
        if resource_type:
            definition = schema.get_definition(resource_type)
            if definition is not None:
                definitions.append(definition)
        else:
            definitions.extend(schema.definitions)
        for definition in definitions:
            relation = _find_relation(definition, relation_name)
            if relation is not None and relation.has_backing(resource_id or None):
                return definition.resource_type, relation
        return None


# ---------- Module-level helpers ----------


def mark_relationships_changed(*, using: str | None = None) -> None:
    """Invalidate cached permission decisions after relationship rows changed.

    Backend writes call this themselves. Lifecycle code that changes rows
    outside ``write_relationships`` / ``delete_relationships`` (for example
    the ``post_delete`` cascade) calls it so every local backend instance and
    every evaluator scope in this process drops its decisions.
    """
    global _relationship_generation
    with _backend_registry_lock:
        _relationship_generation += 1
    from ..models import active_relationship_model
    from ..snapshot import broken

    # A write inside a read snapshot (SQLite cannot refuse it) ends its standing.
    broken(using or active_relationship_model().objects.db)
    from django.db import connections, transaction

    written = _uncommitted_transactions()
    for connection in connections.all(initialized_only=True):
        outermost = _transaction_marker(connection)
        if outermost is _MANUAL_TRANSACTION:
            written[connection.alias] = _MANUAL_TRANSACTION
        elif outermost is not None:
            if written.get(connection.alias) is not outermost:
                written[connection.alias] = outermost
                transaction.on_commit(
                    partial(_forget_uncommitted, connection.alias, outermost),
                    using=connection.alias,
                )


def _manual_transaction(connection: Any) -> bool:
    """Whether ``connection`` is in a transaction the application ends itself.

    Autocommit is off and no ``atomic`` block owns the commit: none is open, or
    the outermost was entered with autocommit already off and leaves the
    transaction open on exit.
    """
    if connection.connection is None:
        return False
    if connection.in_atomic_block:
        return not connection.commit_on_exit
    return not connection.get_autocommit()


def _transaction_marker(connection: BaseDatabaseWrapper) -> object | None:
    """Identify the transaction owning a relationship or type-column write."""
    if _manual_transaction(connection):
        return _MANUAL_TRANSACTION
    if connection.in_atomic_block and connection.atomic_blocks:
        return connection.atomic_blocks[0]
    return None


def _uncommitted_transactions() -> dict[object, object]:
    written: dict[object, object] | None = getattr(_uncommitted_relationships, "written", None)
    if written is None:
        written = _uncommitted_relationships.written = {}
    return written


def _forget_uncommitted(alias: str, transaction: object) -> None:
    """The transaction committed: its rows stay, and every thread may read them now.

    The generation moved when the rows were written. A scope on another thread
    may have read between that write and this commit, so it moves again.
    """
    global _relationship_generation
    written = _uncommitted_transactions()
    if written.get(alias) is transaction:
        del written[alias]
    with _backend_registry_lock:
        _relationship_generation += 1


def uncommitted_relationship_writes(using: str) -> bool:
    """Whether this thread wrote relationship rows in the transaction still open on ``using``.

    The rows may roll back, so nothing read from them is kept until that
    transaction ends: by commit, or when the connection is seen outside it. A
    rolled-back transaction whose outermost ``atomic`` object is entered again
    (a decorated function) still counts as open until the thread is seen
    outside a transaction, and a transaction the application ends itself counts
    as open until autocommit returns; both only cost reads.
    """
    from django.db import connections

    written = _uncommitted_transactions()
    recorded = written.get(using)
    if recorded is None:
        return False
    connection = connections[using]
    still_open = _transaction_marker(connection) is recorded
    if not still_open:
        del written[using]
    return still_open


# The stored decoder and loader currently read no settings. Backing resolution
# uses resources.py for the type mappings and _id.py for the prefix and keys.
# Reloading for anything else would give an unchanged baseline a new identity
# and prevent reuse of every statement compiled against it.
_SCHEMA_SETTINGS = frozenset(
    {
        "REBAC_GROUP_TYPE",
        "REBAC_RESOURCE_ID_ATTR",
        "REBAC_TYPE_PREFIX",
        "REBAC_USER_ID_ATTR",
        "REBAC_USER_TYPE",
    }
)


def mark_db_loaded_schemas_stale(*, setting: str | None = None, **kwargs: Any) -> None:
    """Invalidate on policy writes (no setting) and schema-dependent settings changes."""
    if setting is not None and setting not in _SCHEMA_SETTINGS:
        return
    with _backend_registry_lock:
        backends = list(_db_loaded_backends)
    for backend in backends:
        backend.mark_schema_stale()


setting_changed.connect(mark_db_loaded_schemas_stale)
