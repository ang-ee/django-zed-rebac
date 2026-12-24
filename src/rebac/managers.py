"""RebacManager + RebacQuerySet.

Per ARCHITECTURE.md § Three actor-resolution paths:
  1. Per-queryset actor/action (.with_actor / .with_action)
  2. Per-queryset sudo (.sudo) — bypass with a mandatory reason
  3. current_actor() ContextVar — populated by middleware / Celery hooks
  4. Fallback — STRICT_MODE=True raises; else system_context()

The actor lives on the queryset instance (NOT a ContextVar). It survives
chaining via `_clone()`; `_fetch_all()` and the iterators stamp it onto every
loaded instance (it is not visible inside `from_db()`).
"""

from __future__ import annotations

import copy
import re
import weakref
from collections import Counter
from collections.abc import AsyncIterator, Callable, Collection, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager
from contextvars import Context, ContextVar, copy_context
from enum import Enum, auto
from functools import partial
from itertools import islice
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, NoReturn, Self, TypeVar, cast, overload

from asgiref.sync import sync_to_async
from django.core.exceptions import FieldDoesNotExist
from django.db import connections, models, router, transaction
from django.db.models.expressions import Col, RawSQL
from django.db.models.sql import Query
from django.db.models.sql.subqueries import UpdateQuery
from django.db.models.sql.where import ExtraWhere, NothingNode, WhereNode

from . import rowscope, structural
from ._id import model_identity_fields, resource_id_attr
from .actors import (
    ActorLike,
    current_sudo_reason,
    grant_subject_ref,
    require_sudo_allowed,
    resolve,
    to_subject_ref,
)
from .actors import current_actor as _current_actor
from .actors import enforcing as _enforcing
from .actors import is_sudo as _is_sudo_ambient
from .compile import ctes
from .compile.ctes import RootQuery
from .errors import MissingActorError, PermissionDenied
from .evaluator import PermissionEvaluator, _counting, _current_evaluator, current_evaluator
from .field_visibility import (
    apply_field_visibility,
    backend_schema,
    effective_field_deny_mode,
    gated_read_fields,
    held_ids,
    runtime_field_deny_mode,
    validate_field_deny_mode,
    warn_raise_mode_degrades,
)
from .resources import model_read_action, model_resource_type
from .schema.cache import SchemaScope, operation_scope, schema_compilation, schema_operation
from .types import FieldDenyMode, ObjectRef, SubjectRef

_M = TypeVar("_M", bound=models.Model)


class _ScopeWhere(WhereNode):
    """A removable authorization restriction, separate from caller predicates."""


class _Decision(NamedTuple):
    """What a queryset's scope is built for: whatever it depends on that two evaluations of
    one queryset object can see differently (ARCHITECTURE.md § Querysets: a scope is decided
    where it is evaluated).

    ``actor`` and ``bypass`` are ``effective_actor()``: the pins, an ambient ``sudo()`` or
    ``system_context()`` block, the ambient actor, ``REBAC_ENABLED``. ``using`` is the
    database the statement reads: a scope is compiled for one (its SQL, and the profile
    and witnesses read there). What the scope pins when it is built (its policy; its
    caveat verdicts, taken from the stored caveat payloads under that policy revision,
    with no request context; the constant-arm witnesses an evaluator scope decides) is not
    part of a decision: it can only leave rows out, never add one, as the policy's revision
    fence does, except that a covering witness admits every row inside the evaluator scope
    that decided it (``CONS.covered-read-scope``). Nor is a structural delivery: it is never kept beyond the evaluation it
    serves (``RebacQuerySet._apply_scope_in_place``). A queryset embedded in a statement
    with nothing of its own pinned is decided by each statement that compiles it
    (``_RebacQuery.as_sql``).
    """

    actor: SubjectRef | None
    bypass: bool
    using: str
    origin: rowscope.Origin = "other"


class _CompileOnly(Enum):
    ACTIVE = auto()


# While a statement executes: the embedded bypasses its rendering used, keyed by
# bypass entry and reason. ``_CompileOnly`` while a top-level statement is only
# rendered (``str(query)``), which audits nothing.
_executing_bypass_audits: ContextVar[dict[tuple[_BypassEntry, str], None] | _CompileOnly | None] = (
    ContextVar("rebac_executing_bypass_audits", default=None)
)


class _BypassEntry:
    """One instance bypass or queryset sudo, system context or write-scope entry.

    A ``scoped_for_write()`` entry carries the resolved writer through the
    unredacted read and its audit. Every clone refuses writes.

    An instance's validation, checks and writes, or top-level executions of
    querysets derived from the call, audit it (``audit``) once per actor and
    evaluator scope (the request; outside one, once per actor), counting a row
    written inside a transaction only if it commits. An embedded use is
    audited with each statement that executes it, keyed by this entry and its
    reason (``_emit_embedded``). ``ambient`` marks the bypass of an enclosing
    ``sudo()`` block that a queryset pinned (``RebacQuerySet._capture_ambient_bypass``).
    """

    __slots__ = ("_mark", "ambient", "read_only", "writer")

    def __init__(
        self, *, ambient: bool = False, read_only: bool = False, writer: SubjectRef | None = None
    ) -> None:
        self.ambient = ambient
        self.read_only = read_only
        self.writer = writer
        # The last row written: its actor, its evaluator scope, and while its
        # transaction is open, the connection and the commit hook that confirm it.
        self._mark: (
            tuple[
                SubjectRef | None,
                weakref.ref[PermissionEvaluator] | None,
                Any,
                Callable[[], None] | None,
            ]
            | None
        ) = None

    def require_writable(self) -> None:
        """The read-only restriction follows the same clones as the write-scope audit."""
        if self.read_only:
            raise TypeError("scoped_for_write() is read-only. Write through the original queryset.")

    def audit(self, reason: str, *, actor: SubjectRef | None = None) -> None:
        """Write the bypass row unless this actor already has one in this evaluator scope.

        A row written inside a transaction counts once the transaction commits,
        and meanwhile while its commit hook is registered on this thread's
        connection: a rollback, of a savepoint too, removes the hook with the
        row, so the next use writes it again.
        """
        from .audit import audit_enabled
        from .models import PermissionAuditEvent

        if not audit_enabled():
            return

        actor = self.writer or actor or _current_actor()
        evaluator = current_evaluator()
        connection = transaction.get_connection(router.db_for_write(PermissionAuditEvent))
        mark = self._mark
        if mark is not None and mark[0] == actor:
            _actor, written_in, pending, hook = mark
            # A closed scope's reference is dead: it is no longer this one.
            same = (
                evaluator is None if written_in is None else written_in() is evaluator is not None
            )
            if hook is not None:
                # Django's own list of the hooks still to run at commit.
                if (
                    same
                    and pending is connection
                    # Each entry is (savepoint ids, callable, robust).
                    and any(entry[1] is hook for entry in connection.run_on_commit)
                ):
                    return
            elif same:
                return
        from .audit import emit_bypass

        if not emit_bypass(reason, actor=actor, auditing=True):
            # An audit-disabled use owns no row and must not suppress a later
            # opted-in use of the same queryset or instance entry.
            return
        scope = weakref.ref(evaluator) if evaluator is not None else None
        if connection.in_atomic_block:
            from .audit import AuditConfirmation

            confirm = AuditConfirmation(self)
            connection.on_commit(confirm)
            self._mark = (actor, scope, connection, confirm)
        else:
            # Committed in autocommit; under manual transaction management, or in
            # an event loop (the row was written from a worker thread), unknown.
            # The attribute is read without opening a connection.
            self._mark = (actor, scope, None, None) if connection.autocommit else None


def _emit_bypass(reason: str, *, actor: SubjectRef | None = None) -> None:
    from .audit import emit_bypass

    emit_bypass(reason, actor=actor or _current_actor())


def _emit_embedded(entry: _BypassEntry, reason: str) -> None:
    """Audit an embedded bypass where its statement executes.

    A captured ``sudo()`` block is covered by the row of the block that is
    active, if any.
    """
    if not (entry.ambient and _is_sudo_ambient()):
        _emit_bypass(reason, actor=entry.writer)


def _emit_executed_bypasses(reasons: dict[tuple[_BypassEntry, str], None]) -> None:
    for entry, reason in reasons:
        _emit_embedded(entry, reason)


class _RelatedSelectionCompiler(ctes.CompilerMixin):
    """Keep unconstrained instance selections from testing hidden key existence."""

    def get_related_selections(self, select: Any, *args: Any, **kwargs: Any) -> Any:
        query = cast(Any, self).query
        before = set(query.alias_map)
        result = cast(Any, super()).get_related_selections(select, *args, **kwargs)
        if isinstance(query, _RebacQuery):
            for alias, join in tuple(query.alias_map.items()):
                field = getattr(join, "join_field", None)
                field = getattr(field, "field", field)
                if (
                    alias not in before
                    and getattr(join, "join_type", None) == "INNER JOIN"
                    and isinstance(field, models.ForeignObject)
                    and not getattr(field, "db_constraint", False)
                ):
                    query.alias_map[alias] = cast(Any, join).promote()
                    query.promote_joins(
                        child
                        for child, nested in query.alias_map.items()
                        if getattr(nested, "parent_alias", None) == alias
                    )
        return result


class _BypassAuditCompilerMixin(_RelatedSelectionCompiler):
    """Audit execution outside the statement collector and CTE renderer."""

    _jit_mixin_prefix = "RebacAudit"
    _rebac_audit_top_level: bool
    _rebac_audit_rendered_sql: bool
    _rebac_schema_pending: SchemaScope | None = None

    def as_sql(self, *args: Any, **kwargs: Any) -> Any:
        # Consume creation's pin through the native MRO, so compiler mixins
        # installed after get_compiler() retain their own as_sql entry point.
        # Only this render can use the pending pin, even if rendering fails.
        scope, self._rebac_schema_pending = self._rebac_schema_pending, None
        scope_token = None
        if operation_scope.get() is None:
            scope = scope or SchemaScope()
            scope_token = operation_scope.set(scope)
        compiler = cast(Any, self)
        compile_only = self._rebac_audit_top_level and _executing_bypass_audits.get() is None
        marker = _executing_bypass_audits.set(_CompileOnly.ACTIVE) if compile_only else None
        try:
            _check_subquery(compiler.query, compiler.connection.alias)
            sql = cast(Any, super()).as_sql(*args, **kwargs)
            self._rebac_audit_rendered_sql = bool(sql[0])
            pending = getattr(compiler.query, "_rebac_pending_bypass_audit", None)
            state = _executing_bypass_audits.get()
            if pending is not None and sql[0]:
                if isinstance(state, dict):
                    state.setdefault(pending, None)
                elif state is None:
                    # A third-party statement without an execution owner must
                    # still audit an embedded bypass before it can run.
                    _emit_embedded(*pending)
            return sql
        finally:
            if marker is not None:
                _executing_bypass_audits.reset(marker)
            if scope is not None:
                scope.clear()
            if scope_token is not None:
                operation_scope.reset(scope_token)

    def execute_sql(self, *args: Any, **kwargs: Any) -> Any:
        self._rebac_audit_rendered_sql = False
        reasons: dict[tuple[_BypassEntry, str], None] = {}
        token = _executing_bypass_audits.set(reasons)
        try:
            with ctes.isolated():
                result = cast(Any, super()).execute_sql(*args, **kwargs)
        finally:
            _executing_bypass_audits.reset(token)
        if self._rebac_audit_rendered_sql:
            _emit_executed_bypasses(reasons)
        return result


class _BypassAuditQuery(Query):
    """Collect embedded bypasses while the statement renders; audit them once it executes."""

    def chain(self, klass: Any = None) -> Any:
        chained = super().chain(klass)
        if klass is UpdateQuery:
            # QuerySet.update() switches its Query to UpdateQuery before the
            # write executes. Keep the audit hook on that compiled statement.
            chained.__class__ = _BypassAuditUpdateQuery
        elif klass is Query:
            # An UPDATE's pre-select of its keys is a statement of its own: it
            # audits what it executed even when the UPDATE then finds no row.
            chained.__class__ = _BypassAuditQuery
        return chained

    def get_compiler(self, *args: Any, **kwargs: Any) -> Any:
        compiler = super().get_compiler(*args, **kwargs)
        root = ctes.root_call(args, kwargs)
        compiler = ctes.outer_compiler_mixin(compiler, _BypassAuditCompilerMixin, root=root)
        # Django passes a connection for set operands, even on a plain
        # base-manager query carrying a previously prepared scope.
        compiler._rebac_scope_embedded = not root
        # Query.as_sql() creates a compiler with connection= for a subquery.
        # Only a top-level render marks a compile without execution.
        compiler._rebac_audit_top_level = (
            bool(args and args[0] is not None) or kwargs.get("using") is not None
        )
        compiler._rebac_audit_rendered_sql = False
        return compiler

    def get_aggregation(self, using: str, aggregate_exprs: Any) -> Any:
        # Django can wrap a sliced or distinct COUNT in a plain AggregateQuery,
        # whose compiler does not inherit this query's execution hook.
        reasons: dict[tuple[_BypassEntry, str], None] = {}
        token = _executing_bypass_audits.set(reasons)
        try:
            with ctes.isolated():
                result = super().get_aggregation(using, aggregate_exprs)
        finally:
            _executing_bypass_audits.reset(token)
        _emit_executed_bypasses(reasons)
        return result


class _BypassAuditUpdateQuery(_BypassAuditQuery, UpdateQuery):
    """UpdateQuery with the embedded-bypass execution hook."""


class _RebacQuery(RootQuery, _BypassAuditQuery):
    """Cover expressions which copy QuerySet.query without resolving the QS."""

    _rebac_state: dict[str, Any]
    # Django builds these bounded pk subqueries while combining sliced
    # querysets. They inherit the combination's policy, not a separate actor.
    _rebac_boolean_operand = False

    # The bypass entry and reason of an embedded queryset. Clones of one entry
    # share its identity, so a statement that uses it in several expressions
    # audits it once, after it executes.
    _rebac_pending_bypass_audit: tuple[_BypassEntry, str] | None = None

    # Django constructs a query of this class itself only as a piece of the
    # statement it is building: the NOT EXISTS of an exclude() across a to-many
    # relation (Query.split_exclude). A queryset's query gets this class by
    # assignment and never runs __init__, so a query constructed here is not an
    # embedded queryset. It has no scope decision of its own; the queryset
    # that owns the statement scopes it.
    _rebac_statement_part = False

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._rebac_statement_part = True

    @property
    def _rebac_owned_part(self) -> bool:
        """Whether this query is a piece of a statement that the queryset owning it scopes:
        a Boolean combination's bounded operand, or a query Django constructs itself."""
        return self._rebac_boolean_operand or (
            self._rebac_statement_part and not hasattr(self, "_rebac_state")
        )

    def _decided_elsewhere(self, *, using: str) -> bool:
        """Whether this embedded scope was decided for another decision than the one the
        statement compiling it makes now. Raises ``MissingActorError`` where that statement
        has no actor and no bypass in force, for a queryset that pins neither, in strict
        mode.

        An unqualified nested queryset runs on its statement's connection. Its
        router's default is only provisional while the expression is built.
        An explicitly named database remains part of the queryset's decision.
        """
        if self._rebac_owned_part or self._rebac_checked is True:
            return False
        state = getattr(self, "_rebac_state", {})
        queryset: RebacQuerySet[Any] = RebacQuerySet(
            model=self.model, query=self, using=state.get("_db")
        )
        for name, value in state.items():
            setattr(queryset, name, value)
        actor, bypass = queryset.effective_actor(strict=True)
        held = cast(_Decision | None, getattr(self, "_rebac_scope_for", None))
        if held is None or (held.actor, held.bypass) != (actor, bypass):
            return True
        if held.using != (state.get("_db") or using):
            return True
        # The same decision, a bypass, and not the same one: the bypass of the block it
        # was resolved in, captured there, with no block in force where it compiles (in
        # non-strict mode a read with no actor in force reads every row and audits
        # nothing). A queryset that captured a block's bypass of its own (``scoped()``)
        # keeps it.
        pending = self._rebac_pending_bypass_audit
        return (
            pending is not None
            and pending[0].ambient
            and not queryset._rebac_ambient_bypass
            and not _is_sudo_ambient()
        )

    @schema_compilation
    def get_compiler(self, *args: Any, **kwargs: Any) -> Any:
        # QuerySet.query is also consumed without resolve_expression(): CTE
        # bodies, a plain queryset's set operands, and direct SQL compilation.
        # Its owner state is captured by that native property; decide it here,
        # on the actual connection, without authorizing mere construction.
        using = args[0] if args else kwargs.get("using")
        connection = args[1] if len(args) > 1 else kwargs.get("connection")
        alias = using or (connection.alias if connection is not None else None)
        if alias is not None and self._decided_elsewhere(using=alias):
            prepared = self._prepare_scope(using=alias)
            return super(_RebacQuery, prepared).get_compiler(*args, **kwargs)
        return super().get_compiler(*args, **kwargs)

    @schema_operation
    def as_sql(self, compiler: Any, connection: Any) -> Any:
        if self._decided_elsewhere(using=connection.alias):
            # Resolved again into the statement being compiled, as Django resolves
            # a condition again when it compiles (``Lookup.process_lhs``): decided
            # here, checked for that decision, then compiled.
            again = self.resolve_expression(
                compiler.query, allow_joins=True, reuse=None, _rebac_using=connection.alias
            )
            return super(_RebacQuery, again).as_sql(compiler, connection)
        return super().as_sql(compiler, connection)

    # A resolved actor-scoped subquery carries what checking it needs, and
    # is checked once for each decision: with the statement that holds it, when
    # that statement is checked (sharing its schema read), else when it is
    # compiled.  Django resolves it again while compiling the enclosing statement
    # (a lookup's left-hand side); for the same decision that changes nothing the
    # check read, for another it is checked again, with the actor decided then.
    # ``_rebac_checked`` holds the databases it was checked on (``_check_subquery``):
    # one query object can be compiled into statements on several, and a field
    # the actor reads on one says nothing of another.  ``True``: an operand of a
    # set combination, which the combination's own check reads on any database.
    _rebac_check: tuple[RebacQuerySet[Any], SubjectRef | None] | None = None
    _rebac_checked: bool | frozenset[str] = False

    @schema_operation
    def _prepare_scope(self, *, using: str | None) -> Self:
        previous = getattr(self, "_rebac_scope_for", None)
        clone = cast(Self, self.clone())
        # The audit follows this resolution's decision: Django resolves a
        # condition again when the statement compiles, under the actor then.
        clone._rebac_pending_bypass_audit = None
        state = getattr(self, "_rebac_state", {})
        queryset: RebacQuerySet[Any] = RebacQuerySet(
            model=self.model, query=clone, using=state.get("_db")
        )
        for name, value in state.items():
            setattr(queryset, name, value)
        # Embedded, the queryset's scope is decided here, as at any evaluation: the
        # scope its query carries is kept only for the same decision, read from the
        # query itself (an eager ``scoped()`` queryset's pins keep it the same). With
        # no actor and no bypass in force, strict mode refuses, as reading it does.
        # Building an expression runs no query, so it writes no audit row
        # (annotations are built at import time, during app initialisation).
        with ctes.isolated():
            clone = cast(
                Self,
                queryset._apply_scope_in_place(
                    audit=False, using=state.get("_db") or using, origin="embedded"
                ),
            )
        decision = cast(_Decision, cast(Any, clone)._rebac_scope_for)
        actor, bypass = decision.actor, decision.bypass
        if bypass:
            queryset._capture_ambient_bypass()
        reason = queryset._bypass_audit_reason(embedded=True) if bypass else None
        pending = (queryset._rebac_bypass_entry, reason) if reason is not None else None

        if bypass:
            clone._rebac_check = None
        elif not (self._rebac_checked and previous == decision):
            # This subquery carries its own scope decision, so it answers for
            # what it selects, filters and orders on, whether its scope was
            # applied here or earlier (scoped(), or an evaluation that was
            # refused). It is checked as resolved into the enclosing
            # statement, as Django compiles it; the columns of the outer row it
            # refers to are the outer query's to answer for.
            cast(Any, queryset)._fields = tuple(clone.values_select) or None
            clone._rebac_check = (queryset, actor)
            clone._rebac_checked = False
        if pending is not None:
            clone._rebac_pending_bypass_audit = pending
        return clone

    @schema_operation
    def resolve_expression(self, *args: Any, **kwargs: Any) -> Self:
        using = kwargs.pop("_rebac_using", None)
        ctes.rebase_query(args[0] if args else kwargs.get("query"), _BypassAuditQuery)
        if self._rebac_owned_part:
            return cast(Self, super().resolve_expression(*args, **kwargs))
        clone = self._prepare_scope(using=using)
        # Resolving writes on conditions. Own them before Django remaps aliases.
        clone.where = _own_conditions(clone.where)
        clone.annotations = {
            name: _own_conditions(value) for name, value in clone.annotations.items()
        }
        return cast(Self, Query.resolve_expression(clone, *args, **kwargs))


def _own_conditions(expression: Any) -> Any:
    """A copy of an expression tree whose where nodes and lookups are copies.

    Django resolves a where tree by assigning each lookup's ``lhs`` and ``rhs`` in place
    (``WhereNode._resolve_node``), on lookups that a clone shares with the query it was
    cloned from. Resolved from this copy, an embedded queryset writes on the copy: the
    statement it is embedded in, compiled under another actor, is left as it was. Nested
    queries are not entered; each resolved through ``_RebacQuery.resolve_expression``
    copies its own.
    """
    if isinstance(expression, WhereNode):
        clone = copy.copy(expression)
        clone.children = [_own_conditions(child) for child in expression.children]
        return clone
    if isinstance(expression, Query) or not hasattr(expression, "get_source_expressions"):
        return expression
    sources = expression.get_source_expressions()
    if not sources:
        return expression
    clone = expression.copy()
    clone.set_source_expressions([_own_conditions(source) for source in sources])
    return clone


def _compiling_in(called: Context) -> Context:
    """The context a lazily read statement compiles its first rows in: the one its read was
    called in, without the evaluator scope it was called in if that has closed since. Its
    caches ended with it; a statement compiled outside an evaluator scope reads no profile."""
    evaluator = called.get(_current_evaluator)
    if evaluator is not None and evaluator._schema_scope.users == 0:
        called.run(_current_evaluator.set, None)
    return called


def _check_subquery(query: Query, using: str) -> None:
    """Check an actor-scoped subquery once for its decision, as resolved into its statement.

    ``using`` is the database that statement runs on: a nested queryset that
    names none runs there, and its field gates are asked there.
    """
    pending = getattr(query, "_rebac_check", None)
    checked: bool | frozenset[str] = getattr(query, "_rebac_checked", False)
    if pending is None or checked is True or (checked and using in checked):
        return
    queryset, actor = pending
    with ctes.isolated():
        queryset._guard_projected_field_reads(actor, False, query=query, using=using)
    cast(Any, query)._rebac_checked = frozenset({*(checked or ()), using})


def _nested_queries(expression: Any, *, boolean_operands_only: bool = False) -> Iterator[Query]:
    """The queries nested anywhere in an expression, or in a query's clauses."""
    if isinstance(expression, Query):
        group_by = expression.group_by if isinstance(expression.group_by, tuple) else ()
        conditions = [
            getattr(getattr(join, "filtered_relation", None), "resolved_condition", None)
            for join in expression.alias_map.values()
        ]
        parts: Iterable[Any] = (
            expression.where,
            *expression.annotations.values(),
            *expression.select,
            *expression.order_by,
            *group_by,
            *conditions,
            *expression.combined_queries,
        )
    else:
        sources = getattr(expression, "get_source_expressions", None)
        parts = cast(Iterable[Any], sources()) if callable(sources) else ()
    for part in parts:
        if isinstance(part, Query):
            if boolean_operands_only:
                if isinstance(part, _RebacQuery) and part._rebac_boolean_operand:
                    yield part
                # An independently authored subquery owns its own actor; its
                # contents are not operands of the enclosing combination.
                continue
            yield part
        if part is not None:
            yield from _nested_queries(part, boolean_operands_only=boolean_operands_only)


def _outermost_queries(expression: Any) -> Iterator[Query]:
    """The queries nested in an expression that no other query nested in it encloses."""
    if isinstance(expression, Query):
        yield expression
        return
    sources = getattr(expression, "get_source_expressions", None)
    for part in cast(Iterable[Any], sources()) if callable(sources) else ():
        yield from _outermost_queries(part)


class _Readable(models.Case):
    """A gated column as one actor may read it: its value where the actor holds
    ``read__<field>``, ``NULL`` elsewhere (``RebacQuerySet.readable``).

    The guards trust it only as built.  When it is first resolved its cases
    are rebuilt from the model, field and readers it was made with, so a change
    made to them before reaches no statement, and the query it is resolved
    into must be of that model and resource type.
    """

    rebac_actor: SubjectRef
    rebac_field: str
    rebac_model: type[models.Model]
    rebac_readers: models.Exists
    rebac_resolved = False

    def resolve_expression(
        self,
        query: Any = None,
        allow_joins: bool = True,
        reuse: Any = None,
        summarize: bool = False,
        for_save: bool = False,
    ) -> Any:
        if self.rebac_resolved:
            return super().resolve_expression(query, allow_joins, reuse, summarize, for_save)
        model = getattr(query, "model", None)
        if (
            model is None
            or model._meta.concrete_model is not self.rebac_model._meta.concrete_model
            or model_resource_type(model) != model_resource_type(self.rebac_model)
        ):
            used_in = model.__name__ if model is not None else "an expression"
            raise ValueError(
                f"readable({self.rebac_field!r}) of {self.rebac_model.__name__} is used in "
                f"a query of {used_in}: build it from a queryset of that model."
            )
        built = self.copy()
        built.cases = [models.When(self.rebac_readers, then=models.F(self.rebac_field))]
        built.default = models.Value(None)
        resolved = super(_Readable, built).resolve_expression(
            query, allow_joins, reuse, summarize, for_save
        )
        resolved.rebac_resolved = True
        return resolved


def _without_scope(node: WhereNode) -> WhereNode:
    clone = node.clone()
    clone.children = [
        _without_scope(child) if isinstance(child, WhereNode) else child
        for child in node.children
        if not isinstance(child, _ScopeWhere)
    ]
    return clone


def _without_query_scope(query: Query) -> Query:
    clone = query.clone()
    # The decision belongs to the scope removed here (RebacQuerySet._apply_scope_in_place).
    clone.__dict__.pop("_rebac_scope_for", None)
    if isinstance(clone, _RebacQuery) and clone._rebac_boolean_operand:
        clone._rebac_check = None
        clone._rebac_checked = False
        clone._rebac_pending_bypass_audit = None
    clone.where = _without_scope(clone.where)
    clone.where = clone.where.replace_expressions(
        {
            operand: _without_query_scope(operand)
            for operand in _nested_queries(clone.where, boolean_operands_only=True)
        }
    )
    clone.combined_queries = tuple(_without_query_scope(part) for part in clone.combined_queries)
    return clone


def _clause_expressions(
    query: Query,
    using: str,
    *,
    clears_ordering: bool | None,
    reader: SubjectRef | None = None,
) -> tuple[list[Any], bool]:
    """What a query filters, groups, orders and deduplicates on, as Django compiles it.

    For the query and every operand of its set combinations: the ``where``
    clause with the conditions of the filtered relations and CTE joins it
    joins, the explicit ``GROUP BY``, the ``distinct(*fields)`` columns and the ordering,
    all without the library's own scope.  ``clears_ordering`` is how the
    operation treats the query's ordering, as ``Query.clear_ordering(force=)``:
    ``True`` drops it (an existence test, a write), ``False`` keeps it only on
    a sliced or ``distinct(*fields)`` query (a count, an aggregate), ``None``
    keeps it (iteration).  The second value tells whether any of it is SQL
    written by hand.
    """
    scoped = _without_query_scope(query)
    if clears_ordering is not None:
        scoped.clear_ordering(force=clears_ordering)
    expressions: list[Any] = []
    literal = False
    for part in _selections(scoped):
        clauses = _compiled_ordering(part, using, select_related=clears_ordering is None)
        if not part.combinator:
            # A combination compiles only its operands' clauses, plus its ordering.
            clauses.append(part.where)
            if isinstance(part.group_by, tuple):
                clauses.extend(part.group_by)
            clauses.extend(_remaining_join_reads(part))
            for join in part.alias_map.values():
                condition = getattr(
                    getattr(join, "filtered_relation", None), "resolved_condition", None
                )
                if condition is not None:
                    clauses.append(condition)
                # django-cte joins have expressions instead of Django join fields.
                on_clause = getattr(join, "on_clause", None)
                if on_clause is not None:
                    clauses.append(on_clause)
            clauses.extend(part.resolve_ref(name) for name in part.distinct_fields)
        literal |= any(_has_opaque_write_expression(e) for e in clauses)
        for clause in clauses:
            expressions.extend(
                _expression_columns(
                    clause, frozenset(part.external_aliases), reader=reader, queries=(part,)
                )
            )
    return expressions, literal


def _hidden_from(
    actor: SubjectRef | None,
    model: type[models.Model],
    names: Iterable[str],
    using: str | None,
) -> list[str]:
    """The gated fields of ``model`` among ``names`` that some row hides from the actor.

    An actor whose ``read__<field>`` holds on every row of the type (a grant
    that does not depend on the row) reads the field everywhere. ``using`` is
    the database the rows in question are on: the grant is looked for there.
    """
    from .backends import backend

    resource_type = model_resource_type(model)
    return sorted(
        name
        for name in names
        if actor is None
        or resource_type is None
        or not backend().grants_all(
            subject=actor, action=f"read__{name}", resource_type=resource_type, using=using
        )
    )


class _FieldInspectionCompiler(_RelatedSelectionCompiler):
    """Resolve clauses with Django's compiler, without producing any SQL.

    Field guards inspect a copy stripped of the permission predicate. Such
    a copy must neither prepare that predicate again nor become a way to
    render or execute an unscoped statement.
    """

    _jit_mixin_prefix = "RebacFieldInspection"

    def as_sql(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise PermissionDenied("A field-guard inspection compiler cannot produce or execute SQL.")

    execute_sql = as_sql
    compile = as_sql


def _remaining_join_reads(query: Query) -> Iterable[Col]:
    """Live FROM joins that remove or multiply rows, even without a selected value.

    A to-one LEFT JOIN or constrained non-null INNER JOIN used to load an instance
    preserves its root's cardinality; its keys belong to the projection.
    Nullable or unconstrained INNER joins and multi-valued paths affect every consumer.
    A target pk is only an alias reference here: the column walker attributes
    the actual compared keys and extra restrictions of that path.
    """
    for alias, join in query.alias_map.items():
        if not query.alias_refcount.get(alias):
            continue
        pairs = getattr(join, "join_fields", ())
        if not pairs:
            continue
        relation = getattr(join, "join_field", None)
        forward = getattr(relation, "field", relation)
        affects_rows = getattr(join, "join_type", None) == "INNER JOIN" and (
            getattr(join, "nullable", True) or not getattr(forward, "db_constraint", False)
        )
        current = join
        while getattr(current, "parent_alias", None) is not None:
            relation = getattr(current, "join_field", None)
            affects_rows |= bool(
                getattr(relation, "one_to_many", False)
                or getattr(relation, "many_to_many", False)
                # GenericRel stores the to-many shape on its GenericRelation.
                or getattr(getattr(relation, "field", None), "one_to_many", False)
            )
            current = query.alias_map[current.parent_alias]
        if affects_rows:
            pk = pairs[0][1].model._meta.pk
            if pk is not None:
                yield pk.get_col(alias)


def _compiled_ordering(query: Query, using: str, *, select_related: bool = True) -> list[Any]:
    """The ordering Django's compiler emits for a query.

    The query's own, else its model's default; an ordering by a relation is
    the related model's default, and ``extra(order_by=...)`` is read as
    Django reads it.  A grouped query drops a model's default ordering.  The
    terms are resolved as ``SQLCompiler.get_order_by`` resolves them, without
    compiling them: a subquery may still refer to its outer query.
    """
    connection = connections[using]
    # Construct the vendor's compiler directly for expression inspection,
    # rather than asking the stripped query's execution owner to scope it.
    # The outer mixin refuses every SQL-producing entry point before use.
    # The caller owns this stripped copy. Keep the aliases resolution adds so
    # the clause inspector can follow an ordering column's entire join path.
    compiler = connection.ops.compiler(query.compiler)(query, connection, using)
    compiler = ctes.outer_compiler_mixin(compiler, _FieldInspectionCompiler, root=False)
    if select_related and query.select_related and not query.combinator:
        # FilteredRelation aliases are joined only here, when Django resolves
        # related selections. Resolve without compiling their columns or SQL.
        compiler.get_related_selections([], query.get_select_mask())
    ordering = [
        expression.resolve_expression(compiler.query, allow_joins=True, reuse=None)
        for expression, _ in compiler._order_by_pairs()
    ]
    if compiler._meta_ordering and query.group_by is not None:
        return []
    return ordering


def _expression_columns(
    expression: Any,
    _inner_aliases: frozenset[str] = frozenset(),
    *,
    reader: SubjectRef | None = None,
    queries: tuple[Query, ...] = (),
    _joins: set[tuple[int, str]] | None = None,
    _nested: bool = False,
) -> Iterable[Col]:
    """Columns of the enclosing row that a resolved ORM expression reads.

    A nested query reads two kinds of column: its own tables' (under its own
    aliases, decided by its own scope) and the enclosing row's, reached through
    ``OuterRef``. Only the latter belong to the enclosing projection, so a
    column resolved against an alias of a nested query is not attributed to it.
    A statement part Django builds for the query itself (the ``NOT EXISTS`` of
    an ``exclude()`` across a to-many relation) has no scope of its own: its
    columns are the enclosing query's, like a join.  A ``readable()`` value
    built for ``reader`` reads only what that actor may read.
    """
    if _joins is None:
        _joins = set()
    if isinstance(expression, Col):
        if expression.alias not in _inner_aliases:
            yield expression
            owner = next(
                (query for query in reversed(queries) if expression.alias in query.alias_map),
                None,
            )
            if owner is not None:
                alias = expression.alias
                if (id(owner), alias) not in _joins:
                    _joins.add((id(owner), alias))
                    join = owner.alias_map[alias]
                    parent = getattr(join, "parent_alias", None)
                    if parent is None:
                        return
                    # Django 6.1 compiles join_fields; these are the owning
                    # fields behind both sides of Join.join_cols, also in reverse.
                    parts = [
                        field.get_col(table)
                        for left, right in getattr(join, "join_fields", ())
                        for field, table in ((left, parent), (right, alias))
                    ]
                    relation = getattr(join, "join_field", None)
                    extra = getattr(relation, "get_extra_restriction", None)
                    if callable(extra):
                        parts.append(extra(alias, parent))
                    for part in parts:
                        yield from _expression_columns(
                            part,
                            _inner_aliases,
                            reader=reader,
                            queries=queries,
                            _joins=_joins,
                            _nested=_nested,
                        )
                    # Recursing through the parent-side key already walks up
                    # the path. The visited set also stops the right-side key
                    # from re-entering this same join.
        return
    if (
        reader is not None
        and isinstance(expression, _Readable)
        and expression.rebac_resolved
        and expression.rebac_actor == reader
    ):
        return
    if isinstance(expression, Query):
        statement_part = getattr(expression, "_rebac_statement_part", False) and not hasattr(
            expression, "_rebac_state"
        )
        inner = (
            _inner_aliases
            if statement_part and not _nested
            else _inner_aliases | frozenset(expression.alias_map)
        )
        for part in (
            expression.where,
            *expression.annotations.values(),
            *expression.order_by,
            *expression.select,
            *expression.combined_queries,
            *(_remaining_join_reads(expression) if statement_part and not _nested else ()),
        ):
            yield from _expression_columns(
                part,
                inner,
                reader=reader,
                queries=(*queries, expression),
                _joins=_joins,
                _nested=_nested or not statement_part,
            )
        return
    sources = getattr(expression, "get_source_expressions", None)
    if callable(sources):
        for source in cast(Iterable[Any], sources()):
            yield from _expression_columns(
                source,
                _inner_aliases,
                reader=reader,
                queries=queries,
                _joins=_joins,
                _nested=_nested,
            )


def _selections(query: Query) -> Iterator[Query]:
    """A query and every operand of its set combinations, as Django selects from them.

    A combination returns the columns of each operand.  An operand without a
    projection of its own is given the combination's when it is compiled
    (``SQLCompiler._get_combinator_part_sql``); the same is done here.
    """
    yield query
    selected = query.selected
    for operand in query.combined_queries:
        if selected is not None and operand.selected is None:
            operand = operand.clone()
            operand.set_values(selected)
        yield from _selections(operand)


def _selected_gated(
    model: type[models.Model],
    expressions: Iterable[Any],
    query: Query | None = None,
    *,
    reader: SubjectRef | None = None,
) -> dict[type[models.Model], set[str]]:
    """The gated fields that selected columns and computed values read, by model.

    A column is gated by the model it is read from: the query's own, or one
    the query joins.  A column of the query that encloses ``query`` (an
    ``OuterRef``) is that query's to answer for, and a ``readable()`` value
    built for ``reader`` reads nothing that actor may not read.
    """
    own = gated_read_fields(model)
    outer = frozenset(query.external_aliases) if query is not None else frozenset()
    found: dict[type[models.Model], set[str]] = {}
    for expression in expressions:
        for column in _expression_columns(
            expression, outer, reader=reader, queries=(query,) if query is not None else ()
        ):
            name = column.target.name
            if name in own and _column_on_model_tables(column, model):
                found.setdefault(model, set()).add(name)
            elif name in gated_read_fields(column.target.model):
                found.setdefault(column.target.model, set()).add(name)
    return found


def _filtered_selection_keys(query: Query, reader: SubjectRef | None) -> Iterable[Col]:
    """A multi-hop filtered alias loads no intermediate row to carry redaction."""
    selected = query.select_related
    if not isinstance(selected, dict):
        return
    inspecting = query.clone()
    for name, relation in cast(Any, query)._filtered_relations.items():
        if name in selected and "__" in relation.relation_name:
            yield from _expression_columns(
                inspecting.resolve_ref(name),
                frozenset(query.external_aliases),
                reader=reader,
                queries=(inspecting,),
            )


# The name Django's many-to-many prefetch selects its join key under, followed
# by the column's attname (``ManyRelatedManager.get_prefetch_querysets``).
_PREFETCH_KEY = "_prefetch_related_val_"


def _hand_written_selection(query: Query, using: str) -> bool:
    """Whether the query selects SQL through ``extra()`` that the guard cannot read.

    One use of ``extra(select=...)`` is Django's own: a many-to-many prefetch
    selects the column of the through table that names the row the related
    objects belong to.  It is recognised by what it is, not by its name
    alone: a foreign key column of a model whose table this very statement
    joins, selected as Django writes it and under the name of that column.
    Such an entry reads a key, like any join the ORM builds; a gated column
    of the through model is not one.
    """
    quote = connections[using].ops.quote_name
    # The foreign key columns of the models this statement joins, as Django
    # would select them, by the name Django would select them under.
    keys: dict[str, tuple[str, type[models.Model], str]] = {}
    for join in query.alias_map.values():
        relation: Any = getattr(join, "join_field", None)
        if relation is None or join.table_alias != join.table_name:
            continue
        # CTE join metadata has no Django model. Its body owns its field
        # guards when compiled, and contributes no ORM prefetch-key columns.
        for model in (getattr(relation, "related_model", None), getattr(relation, "model", None)):
            if not isinstance(model, type) or not issubclass(model, models.Model):
                continue
            if model._meta.db_table != join.table_name:
                continue
            for field in model._meta.concrete_fields:
                if field.remote_field is not None and field.column is not None:
                    keys[f"{_PREFETCH_KEY}{field.attname}"] = (
                        f"{quote(join.table_name)}.{quote(field.column)}",
                        model,
                        field.name,
                    )
    for name, (sql, params) in query.extra_select.items():
        key = keys.get(name)
        if key is None or key[0] != sql or params or key[2] in gated_read_fields(key[1]):
            return True
    return False


# ``Query.deferred_loading`` of a query that loads every field of its model.
_EVERY_FIELD: tuple[frozenset[str], bool] = (frozenset(), True)


def _reads_only_as(query: Query, actor: SubjectRef, using: str) -> bool:
    """Whether a query nested in a statement on ``using`` reads only what ``actor`` reads, or under its own public bypass.

    An embedded queryset's query carries the scope decision its embedding took
    (``_RebacQuery._prepare_scope``), judged as the statement will compile it: one taken
    for another actor or bypass than the one in force now is taken again then
    (``_RebacQuery._decided_elsewhere``), so it vouches for nothing. What remains reads
    only as ``actor`` when scoped to ``actor``, or under a bypass its queryset pins with
    ``sudo()`` or ``system_context()``. A plain Django query, a decision for no actor or
    for another one, a non-strict fall-through and an internal capture all read rows
    ``actor`` may not.
    """
    if not isinstance(query, _RebacQuery) or query._decided_elsewhere(using=using):
        return False
    decision = getattr(query, "_rebac_scope_for", None)
    if decision is None:
        return False
    if not decision.bypass:
        return bool(decision.actor == actor)
    state = getattr(query, "_rebac_state", {})
    return state.get("_rebac_sudo_reason") is not None and not state.get("_rebac_internal_bypass")


def _row_query_not_read_as(query: Query, actor: SubjectRef, using: str) -> Query | None:
    """A query nested at any depth in what decides ``query``'s rows that does not read only as ``actor``.

    ``query`` is without the library's own scope. What decides its rows is its
    ``where`` clause (a filter on an annotation included), its explicit ``GROUP BY``,
    its ``distinct(*fields)`` columns and the conditions of its filtered relations,
    and the same of each operand of its set combinations; not what it selects or
    annotates without filtering on, nor its ordering. A query nested there must read
    only as ``actor`` (``_reads_only_as``), and so must, without its own scope, the
    queries nested in what decides its rows. A piece of the statement its owning
    queryset scopes (``_RebacQuery._rebac_owned_part``: the ``NOT EXISTS`` of an
    ``exclude()`` across a to-many relation, a Boolean combination's bounded operand)
    is walked as part of that query; the scope removed from ``query`` itself is its
    caller's to answer for.
    """
    for part in _selections(query):
        group_by = part.group_by if isinstance(part.group_by, tuple) else ()
        conditions = [
            getattr(getattr(join, "filtered_relation", None), "resolved_condition", None)
            for join in part.alias_map.values()
        ]
        distinct = [part.resolve_ref(name) for name in part.distinct_fields]
        for clause in (part.where, *group_by, *conditions, *distinct):
            for nested in _outermost_queries(clause):
                owned = isinstance(nested, _RebacQuery) and nested._rebac_owned_part
                if not owned and not _reads_only_as(nested, actor, using):
                    return nested
                unread = _row_query_not_read_as(_without_query_scope(nested), actor, using)
                if unread is not None:
                    return unread
    return None


def _on_own_tables(query: Query, alias: str) -> bool:
    """Whether ``alias`` is the query's base table, or a table joined to it by multi-table inheritance."""
    join = query.alias_map.get(alias)
    while join is not None and getattr(join, "parent_alias", None) is not None:
        relation = getattr(join, "join_field", None)
        field = getattr(relation, "field", relation)
        if not getattr(getattr(field, "remote_field", None), "parent_link", False):
            return False
        join = query.alias_map.get(join.parent_alias)
    return True


def _column_on_model_tables(column: Col, model: type[models.Model]) -> bool:
    """A parent-table column still belongs to an MTI child's gated fields."""
    return any(column.target is field for field in model._meta.concrete_fields)


def _has_opaque_write_expression(expression: Any) -> bool:
    """Raw SQL can read columns invisible to ORM expression inspection.

    ``RawSQL``, a ``Func`` with a caller-supplied template, and a query that
    carries ``extra()`` SQL all splice literal SQL into the statement, so the
    columns they read cannot be enumerated by :func:`_expression_columns`.
    The expression is inspected as Django resolved it: a ``When`` condition is
    a ``WhereNode`` of lookups, and an ``F()`` over an annotation or alias is
    that annotation.
    """
    if isinstance(expression, (RawSQL, ExtraWhere)):
        return True
    if isinstance(expression, Query):
        if expression.extra or expression.extra_tables or expression.extra_order_by:
            return True
        return any(
            _has_opaque_write_expression(part)
            for part in (
                expression.where,
                *expression.annotations.values(),
                *expression.order_by,
                *expression.select,
                *expression.combined_queries,
            )
        )
    # Func, Case and Subquery all accept a caller-supplied template or joiner
    # through ``**extra``; a function name that is not an identifier is SQL too.
    extra = getattr(expression, "extra", None)
    if isinstance(extra, dict) and {"template", "arg_joiner"} & extra.keys():
        return True
    for attribute in ("template", "arg_joiner"):
        # Subquery and friends store a caller-supplied template on the instance.
        own = getattr(expression, "__dict__", {}).get(attribute)
        if own is not None and own != getattr(type(expression), attribute, None):
            return True
    if isinstance(expression, models.Func):
        function = (
            extra.get("function") if isinstance(extra, dict) and "function" in extra else None
        )
        if function is None:
            function = getattr(expression, "function", None)
        if function is not None and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", str(function)):
            return True
    sources = getattr(expression, "get_source_expressions", None)
    return callable(sources) and any(
        _has_opaque_write_expression(source) for source in cast(Iterable[Any], sources())
    )


def _has_gated_subquery(expression: Any) -> bool:
    """Refuse nested SQL reads whose gated columns cannot be checked per row."""
    if isinstance(expression, Query):
        if expression.model is not None and gated_read_fields(expression.model):
            return True
        if any(
            isinstance(related, type) and gated_read_fields(related)
            for join in expression.alias_map.values()
            if (related := getattr(getattr(join, "join_field", None), "related_model", None))
            is not None
        ):
            return True
        return any(
            _has_gated_subquery(part)
            for part in (
                *expression.annotations.values(),
                expression.where,
                *expression.combined_queries,
            )
        )
    sources = getattr(expression, "get_source_expressions", None)
    return bool(
        callable(sources)
        and any(_has_gated_subquery(part) for part in cast(Iterable[Any], sources()))
    )


def _column_relation_path(query: Query, column: Col) -> str:
    names: list[str] = []
    alias = column.alias
    while alias != query.base_table:
        join = query.alias_map.get(alias)
        field = getattr(join, "join_field", None)
        parent = getattr(join, "parent_alias", None)
        if field is None or parent is None:
            return ""
        names.append(field.name)
        alias = parent
    return "__".join(reversed(names))


class RebacQuerySet(models.QuerySet[_M]):
    """REBAC-aware queryset.

    Use `.with_actor(actor)`, `.as_user(user)`, `.as_agent(agent, on_behalf_of=u)`,
    or `.sudo(reason=...)` to scope. Materialising without any of those AND
    without an ambient actor raises `MissingActorError` when STRICT_MODE is on.

    Generic over the model so the actor verbs preserve the concrete row
    type: ``Post.objects.filter(...).as_user(u).get()`` stays ``Post``.
    """

    # Per-queryset state. Carried through `_clone()`.
    _rebac_actor: SubjectRef | None
    # A related manager's source instance pin: its actor, never its sudo.
    _rebac_relation_actor: SubjectRef | None
    _rebac_relation_scope: bool
    _rebac_action: str | None
    _rebac_sudo_reason: str | None
    _rebac_bypass_entry: _BypassEntry
    _rebac_field_deny: FieldDenyMode | None
    _rebac_select_related_guards: tuple[str, ...]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if type(self._query) is Query:
            self._query.__class__ = _RebacQuery
        self._rebac_actor = None
        self._rebac_relation_actor = None
        self._rebac_relation_scope = False
        self._rebac_action = None
        self._rebac_sudo_reason = None
        self._rebac_bypass_entry = _BypassEntry()
        self._rebac_internal_bypass = False
        self._rebac_ambient_bypass = False
        self._rebac_field_deny = None
        self._rebac_select_related_guards = ()
        self._rebac_eager_scope: Literal["embedded", "other"] | None = None
        self._rebac_aggregate_scope = False
        self._rebac_visibility_applied = False
        # Belongs to the result cache alone, never the query's _rebac_state.
        self._result_cache_reader: tuple[SubjectRef | None, bool] | None = None

    def __getstate__(self) -> dict[str, Any]:
        """Do not transport actor or sudo authority through a pickle."""
        import django

        # Django's implementation calls _fetch_all(), which could run an
        # authorization-sensitive query merely to pickle an inert query.
        state = {**self.__dict__, "_django_version": django.__version__}
        state["_rebac_actor"] = None
        state["_rebac_relation_actor"] = None
        state["_rebac_relation_scope"] = False
        state["_rebac_sudo_reason"] = None
        state["_rebac_bypass_entry"] = _BypassEntry()
        state["_rebac_internal_bypass"] = False
        state["_rebac_ambient_bypass"] = False
        state["_rebac_eager_scope"] = None
        state["_rebac_visibility_applied"] = False
        state["_prefetch_done"] = False
        state["_result_cache"] = None
        state["_result_cache_reader"] = None
        query = state.get("_query")
        if isinstance(query, _RebacQuery):
            query = cast(_RebacQuery, _without_query_scope(query))
            query._rebac_state = {
                name: value
                for name, value in getattr(query, "_rebac_state", {}).items()
                if name
                not in {
                    "_rebac_actor",
                    "_rebac_relation_actor",
                    "_rebac_relation_scope",
                    "_rebac_sudo_reason",
                    "_rebac_bypass_entry",
                }
            }
            state["_query"] = query
        return state

    def raw(
        self, raw_query: Any, params: Any = (), translations: Any = None, using: Any = None
    ) -> Any:
        self._rebac_bypass_entry.require_writable()
        _, bypass = self.effective_actor(strict=True)
        self._audit_bypass_once()
        if not bypass:
            raise PermissionDenied("raw() cannot be actor-scoped; use sudo or system_context")
        raw_method = super().raw
        return raw_method(raw_query, params=params, translations=translations, using=using)

    @property
    def query(self) -> Query:
        # Keep Django's deferred-filter seam and snapshot its owner's pins.
        # Merely constructing/filtering a queryset does not require an actor;
        # _RebacQuery decides this state whenever a consumer compiles its SQL.
        query = super().query
        if isinstance(query, _RebacQuery):
            query._rebac_state = {
                name: value
                for name, value in self.__dict__.items()
                if name.startswith("_rebac_") or name in ("_db", "_hints", "_for_write")
            }
        return query

    @query.setter
    def query(self, value: Query) -> None:  # pyright: ignore[reportIncompatibleVariableOverride]
        # Match Django's public setter without forcing authorization on query
        # construction, filters, or unused relation declarations.
        from django.db.models.query import ValuesIterable

        if value.values_select:
            self._iterable_class = ValuesIterable
        self._query = value

    @schema_operation
    def resolve_expression(self, *args: Any, **kwargs: Any) -> Query:
        ctes.rebase_query(args[0] if args else kwargs.get("query"), _BypassAuditQuery)
        clone = self._clone()
        query = clone.query
        if isinstance(query, _RebacQuery) and query._rebac_boolean_operand:
            # Django's bounded pk subquery for a sliced Boolean operand: the
            # combination scopes and checks it (_scope_query) under the left
            # operand's actor. Its own actor, bypass and audit do not apply,
            # and an operand without an actor is not an error here.
            return cast(Query, super(RebacQuerySet, clone).resolve_expression(*args, **kwargs))
        # Resolution builds an expression; the bypass is audited only when
        # the enclosing statement executes. The query's own resolution checks
        # what it selects, filters and orders on.
        clone._apply_scope_in_place(audit=False, origin="embedded")
        reason = clone._bypass_audit_reason()
        pending = (clone._rebac_bypass_entry, reason) if reason is not None else None
        resolved = cast(Query, super(RebacQuerySet, clone).resolve_expression(*args, **kwargs))
        if pending is not None and isinstance(resolved, _RebacQuery):
            resolved._rebac_pending_bypass_audit = pending
        return resolved

    @schema_operation
    def explain(self, *, format: str | None = None, **options: Any) -> str:
        scoped = self._clone()
        reading = scoped._reading(scoped._apply_scope_in_place())
        scoped._audit_bypass_once()
        reading._guard_projected_field_reads(*scoped.effective_actor(strict=True))
        return super(RebacQuerySet, reading).explain(format=format, **options)

    # Note: a second `_clone` override below combines the actor + scope-flag
    # propagation; this stub kept for readability.

    # ----- Actor verbs -----

    def with_actor(self, actor: Any) -> Self:
        """Pin a SubjectRef on the queryset. Generic verb — accepts any ActorLike."""
        ref = actor if isinstance(actor, SubjectRef) else to_subject_ref(actor)
        clone = self._clone()
        clone._rebac_actor = ref
        clone._rebac_sudo_reason = None
        clone._rebac_bypass_entry = _BypassEntry()
        clone._rebac_internal_bypass = False
        clone._rebac_ambient_bypass = False
        from .relation_loading import rebind_prefetch_actor

        prefetches = cast(Any, clone)._prefetch_related_lookups
        cast(Any, clone)._prefetch_related_lookups = rebind_prefetch_actor(prefetches, ref)
        clone._refresh_scope()
        return clone

    def as_user(self, user: Any) -> Self:
        """Typed shorthand: scope to a Django User."""
        return self.with_actor(to_subject_ref(user))

    def as_agent(self, agent: Any, *, on_behalf_of: Any | None = None) -> Self:
        """Typed shorthand: scope to an agent acting via a Grant."""
        return self.with_actor(grant_subject_ref(agent, on_behalf_of))

    def with_action(self, action: str) -> Self:
        """Pin the REBAC permission used for queryset read scoping."""
        if not action:
            raise ValueError("with_action() requires a non-empty action")
        clone = self._clone()
        clone._rebac_action = action
        clone._refresh_scope()
        return clone

    def on_field_deny(self, mode: FieldDenyMode) -> Self:
        """Override ``REBAC_FIELD_READ_MODE`` for this queryset."""
        if mode == "raise":
            warn_raise_mode_degrades(stacklevel=2)
        clone = self._clone()
        clone._rebac_field_deny = validate_field_deny_mode(mode)
        return clone

    def for_write(self) -> Self:
        """Return a write-target queryset: REBAC row scope kept, field-read
        redaction off.

        Resolving an update/delete target must load every column of the row to
        mutate it, so field-read redaction must not hide columns from the loaded
        instance -- yet the row must still be one the actor may access (row scope
        is applied on materialization as usual). ``for_write()`` is
        ``on_field_deny("allow")`` named for that intent.
        """
        return self.on_field_deny("allow")

    def readable(self, field: str) -> models.Expression:
        """A gated field as this queryset's actor may read it.

        The column on rows where the actor holds ``read__<field>`` and ``NULL``
        elsewhere: the value redaction shows (a conditional permission counts
        as not held).  The field read guards accept it for this actor in a
        filter, an ordering, a grouping or a selection of a query of this
        model.  Under a bypass, or for a field the model's type does not gate,
        it is the column itself.
        """
        model_field = self.model._meta.get_field(field)
        if (
            not getattr(model_field, "concrete", False)
            or model_field.is_relation
            or model_field.name != field
        ):
            raise ValueError(
                f"readable() names a concrete field of {self.model.__name__} that is not "
                f"a relation: {field!r}"
            )
        output_field = cast("models.Field[Any, Any]", model_field).clone()
        output_field.null = True
        actor, bypass = self.effective_actor(strict=True)
        if bypass or actor is None or field not in gated_read_fields(self.model):
            return models.ExpressionWrapper(models.F(field), output_field=output_field)
        readers = (
            type(self)(model=self.model, using=cast(Any, self)._db)
            .with_actor(actor)
            .with_action(f"read__{field}")
            ._scoped_for_aggregate(origin="other")
        )
        mask = models.Exists(readers.filter(pk=models.OuterRef("pk")))
        readable = _Readable(
            models.When(mask, then=models.F(field)),
            default=models.Value(None),
            output_field=output_field,
        )
        readable.rebac_actor = actor
        readable.rebac_field = field
        readable.rebac_model = self.model
        readable.rebac_readers = mask
        return readable

    def scoped(self) -> Self:
        """Return an eagerly scoped clone, including for SQL subquery consumers.

        The resolved actor is pinned to the clone. Caller predicates, database,
        annotations and ordering remain intact; this adds no relationship joins.
        """
        return self._scoped(origin="embedded")

    def _scoped(self, *, origin: Literal["embedded", "other"] = "other") -> Self:
        clone = self._clone()
        actor, bypass = clone.effective_actor(strict=True)
        if actor is not None:
            clone._rebac_actor = actor
        elif bypass:
            clone._capture_ambient_bypass()
        clone._rebac_eager_scope = "other" if self._rebac_eager_scope == "other" else origin
        clone._apply_scope_in_place(origin=clone._rebac_eager_scope)
        return clone

    def scoped_for_aggregate(self) -> Self:
        """Eager row scope for projection, fail-closed without an actor.

        Instance field redaction cannot operate on aggregate/dict rows. The
        caller must validate allowed projection axes separately. SQL cardinality
        of caller-authored joins is preserved; permission scoping adds no joins.
        """
        return self._scoped_for_aggregate(origin="embedded")

    def _scoped_for_aggregate(self, *, origin: Literal["embedded", "other"] = "other") -> Self:
        clone = self.on_field_deny("allow")
        clone._rebac_aggregate_scope = True
        clone._reset_scope()
        return clone._scoped(origin=origin)

    def scoped_for_write(self, *, reason: str) -> Self:
        """Read the writer's selected rows without redaction, for history and keys.

        The original queryset still owns the write and all its gates.
        """
        require_sudo_allowed(reason, allow_when_disabled=True, required=True)
        writer = self._clone()
        writer._for_write = True
        actor, bypass = writer.effective_actor(strict=True)
        # Repeating the verb on a snapshot must keep its writer. A non-strict
        # actorless fallback is never authority to read unredacted values.
        actor = writer._rebac_bypass_entry.writer or actor
        if bypass and (
            not _enforcing() or (actor is None and (writer.is_sudo() or _is_sudo_ambient()))
        ):
            rows = writer._system_capture(reason=reason)
            rows._rebac_eager_scope = "other"
            cast(Any, rows)._db = rows.db
        else:
            rows = writer._rows_in_scope(writer._writing_actor(actor), reason=reason)
        rows._rebac_internal_bypass = False
        rows._rebac_bypass_entry = _BypassEntry(read_only=True, writer=actor)
        return rows

    def _reset_scope(self) -> None:
        # QuerySet.query's public setter switches values_list() to ValuesIterable
        # when values_select is populated. This is an internal SQL replacement;
        # preserve the caller's scalar/tuple/model iterable contract.
        self._query = _without_query_scope(self.query)

    def _refresh_scope(self) -> None:
        self._reset_scope()
        if self._rebac_eager_scope:
            self._apply_scope_in_place()

    def sudo(self, *, reason: str) -> Self:
        """Bypass REBAC for this queryset. Mandatory `reason`."""
        return self._bypass(reason=reason, allow_when_sudo_disabled=False, internal=False)

    def system_context(self, *, reason: str) -> Self:
        return self._bypass(reason=reason, allow_when_sudo_disabled=True, internal=False)

    def _system_capture(self, *, reason: str) -> Self:
        return self._bypass(reason=reason, allow_when_sudo_disabled=True, internal=True)

    def _bypass(self, *, reason: str, allow_when_sudo_disabled: bool, internal: bool) -> Self:
        require_sudo_allowed(reason, allow_when_disabled=allow_when_sudo_disabled)
        clone = self._clone()
        clone._rebac_actor = None
        clone._rebac_sudo_reason = reason
        clone._rebac_bypass_entry = _BypassEntry()
        clone._rebac_internal_bypass = internal
        clone._rebac_ambient_bypass = False
        clone._refresh_scope()
        return clone

    def _capture_ambient_bypass(self) -> None:
        """Pin the enclosing ``sudo()`` block's bypass on this queryset, if it has none of its own.

        The block's authority outlives it in the queryset (an eager scope, a
        resolved expression), so the capture is a bypass of its own, audited
        where it takes effect outside a block.
        """
        if self.is_sudo() or not _is_sudo_ambient():
            return
        self._rebac_sudo_reason = current_sudo_reason()
        self._rebac_bypass_entry = _BypassEntry(ambient=True)
        self._rebac_internal_bypass = True
        self._rebac_ambient_bypass = True

    def _bypass_audit_reason(self, *, embedded: bool = False) -> str | None:
        """The reason to audit for this queryset's bypass, or ``None``.

        A captured block is not audited inside a block. ``embedded`` defers
        that test to the statement that executes it (``_emit_embedded``).
        """
        if (
            self._rebac_sudo_reason is None
            or (self._rebac_internal_bypass and not self._rebac_ambient_bypass)
            or (self._rebac_ambient_bypass and _is_sudo_ambient() and not embedded)
        ):
            return None
        return self._rebac_sudo_reason

    def _audit_bypass_once(self) -> None:
        from .audit import save_check

        if save_check.get() is not None:
            return
        reason = self._bypass_audit_reason()
        if reason is not None:
            self._rebac_bypass_entry.audit(reason)

    def actor(self) -> SubjectRef | None:
        return self._rebac_actor

    def is_sudo(self) -> bool:
        return self._rebac_sudo_reason is not None

    def sudo_reason(self) -> str | None:
        """Return this queryset's own bypass reason, if pinned."""
        return self._rebac_sudo_reason

    # ----- Relation loading -----

    def rebac_select_related(self, *fields: Any) -> Self:
        """``select_related`` plus a post-fetch guard for REBAC-bound targets."""
        clone = self.select_related(*fields)
        if fields == (None,):
            clone._rebac_select_related_guards = ()
            return clone
        from .relation_loading import selected_related_paths

        paths = (
            tuple(str(field) for field in fields)
            if fields
            else selected_related_paths(
                self.model,
                clone.query.select_related,
            )
        )
        clone._rebac_select_related_guards = tuple(
            dict.fromkeys((*self._rebac_select_related_guards, *paths))
        )
        return clone

    def rebac_prefetch_related(self, *lookups: Any) -> Self:
        """``prefetch_related`` with actor-scoped querysets for protected targets."""
        if lookups == (None,):
            return self.prefetch_related(None)
        from .relation_loading import scope_prefetch_lookups

        # A protected prefetch takes the queryset's own pin; with_actor()
        # re-pins it, and without one it resolves when the prefetch runs.
        scoped = scope_prefetch_lookups(
            self.model,
            lookups,
            actor=self._rebac_actor,
            mode=self._rebac_field_deny,
        )
        return self.prefetch_related(*scoped)

    # ----- Materialisation -----

    def effective_actor(self, *, strict: bool = False) -> tuple[SubjectRef | None, bool]:
        """Return ``(actor_ref, is_unscoped)`` for this queryset.

        A related manager gives its fresh queryset the source instance's actor
        pin, never its sudo pin. The queryset's own actor or sudo pin remains
        authoritative. ``scoped_for_aggregate()`` fails closed without an
        actor in either strict mode. In observer mode (``strict=False``), a
        strict-mode no-actor state returns ``(None, False)`` instead of raising.

        Resolution order: queryset sudo, queryset actor, related instance
        actor, ambient sudo, ambient actor, then the strict-mode fallback.
        """
        own_sudo = self.is_sudo()
        pinned_actor = self._rebac_actor
        if pinned_actor is None:
            pinned_actor = self._rebac_relation_actor
        return resolve(
            pinned_actor=pinned_actor,
            pinned_sudo=own_sudo,
            mode="relation" if self._rebac_relation_scope and not own_sudo else "row",
            strict=strict,
            subject_label=f"Queryset on {self.model.__name__}",
            fail_closed=self._rebac_aggregate_scope,
        )

    def _apply_scope_in_place(
        self,
        *,
        audit: bool = True,
        decision: tuple[SubjectRef | None, bool] | None = None,
        executing: bool = False,
        deliver: bool = False,
        origin: rowscope.Origin = "other",
        using: str | None = None,
    ) -> Query:
        """Decide the scope of this evaluation and return the query that carries it.

        The decision (``_Decision``) is taken here at every call, by the function
        that took it the first time: ``effective_actor`` and the database alias,
        asked of the router once. The query carries the decision it was scoped
        for (``_rebac_scope_for``): whether a scope is applied, and for what, is
        read from the query alone, never from a result cache or a record kept
        beside it. A query already scoped for the same decision is returned as
        it is, at the cost of one comparison. Otherwise the scope is built on a
        copy of the query with no scope in it, and the copy, which carries its
        decision, replaces the queryset's query by one assignment once it is
        complete. A scope that raises while it is built therefore leaves the
        queryset as it was, with no part of it, and another thread reading the
        same queryset meanwhile sees one query and its own decision, before or
        after, never one in between and never one with another's decision.

        Only an evaluation that runs its rows now (``deliver``, ``_fetch_all``)
        may be delivered by a running structural prefetch, and a delivered query
        is returned for that evaluation alone: the queryset keeps the query it
        had, so whatever reads it next decides again.

        The predicate tests each selected row's identity (``Meta.rebac_id_attr``
        or ``REBAC_RESOURCE_ID_ATTR``, ``"pk"`` by default) on the queryset's
        database alias, with its policy pinned now. It is added to the
        underlying ``Query``, which also works after ``.get()`` slices the
        queryset, when ``.filter()`` would be rejected. ``executing``: the
        query is a terminal read. Only a fetch can use the correlated form.
        """
        # ``decision`` is an ``(actor, bypass)`` resolved earlier by a lazy
        # reader, which must not resolve the ambient context again.
        actor, bypass = decision if decision is not None else self.effective_actor(strict=True)
        if audit:
            # Before the router is asked: a router that pins reads to the primary after
            # a write sees the bypass audit row first.
            self._audit_bypass_once()
        # A nested query has no connection at resolution time. When its statement
        # compiles, rebuild the entire decision on that connection: witnesses,
        # caveat verdicts, profiles and fences must move together with the scope.
        using = using or self.db
        query = self.query
        held = cast(_Decision | None, getattr(query, "_rebac_scope_for", None))
        # Running an already prepared scope keeps its purpose and pins.
        # Django may still downgrade a root when it renders a subquery.
        if held is not None and (held.actor, held.bypass, held.using) == (actor, bypass, using):
            return query
        origin = self._rebac_eager_scope or ("root" if executing else origin)
        decided = _Decision(actor, bypass, using, origin)
        scoped = _without_query_scope(query)
        cast(Any, scoped)._rebac_scope_for = decided
        # A change of action, alias or boolean operands discarded the eager
        # predicate. The field bypass must never widen the writer's row scope.
        if bypass and self._rebac_bypass_entry.writer is not None and _enforcing():
            self._scope_query(scoped, self._rebac_bypass_entry.writer, origin="other", using=using)
        elif not bypass:
            if deliver:
                # This query is run as it stands: its scope may refer to its own rows.
                with rowscope.executing(scoped):
                    if self._scope_query(
                        scoped, actor, origin=decided.origin, deliver=True, using=using
                    ):
                        # Children of parents the running prefetch admitted: no
                        # permission statement, for this evaluation only.
                        return scoped
            else:
                self._scope_query(scoped, actor, origin=decided.origin, using=using)

        # Set operands belong to this root's policy, even when Django compiles
        # them directly without resolve_expression(). Independent queries in
        # expressions and CTE bodies retain their own owner.
        def owned_parts(query: Query) -> None:
            for part in query.combined_queries:
                if isinstance(part, _RebacQuery):
                    part._rebac_state = dict(getattr(scoped, "_rebac_state", {}))
                    cast(Any, part)._rebac_scope_for = decided._replace(
                        origin="other" if origin == "other" else "embedded"
                    )
                    part._rebac_checked = True
                    part._rebac_pending_bypass_audit = None
                owned_parts(part)

        owned_parts(scoped)
        self._query = scoped
        return scoped

    def _reading(self, query: Query) -> Self:
        """This queryset as one evaluation reads it: its state, with the query the
        evaluation decided.

        Django runs ``self.query`` when it compiles, after the decision. Another
        thread evaluating the same queryset under another decision may replace
        that query in between; the evaluation runs the one it decided, on the
        database it was decided for, without asking the router again. A shallow
        copy, without pickling's ``__getstate__``, which drops the actor.
        """
        reading = object.__new__(type(self))
        vars(reading).update(vars(self))
        reading._query = query
        cast(Any, reading)._db = cast(_Decision, cast(Any, query)._rebac_scope_for).using
        return reading

    @schema_operation
    def _scope_query(
        self,
        query: Query,
        actor: SubjectRef | None,
        *,
        root: Query | None = None,
        origin: rowscope.Origin = "other",
        deliver: bool = False,
        using: str | None = None,
    ) -> bool:
        """Add the scope to ``query``, its operands and its parts.

        ``root`` is the query the scope is built for, the statement itself.
        ``deliver``: the statement runs now, and a running structural prefetch
        may deliver it; the answer is whether it did, adding no scope.
        ``using``: the database decided for it.
        """
        root = query if root is None else root
        using = self.db if using is None else using
        if query is not root and origin != "other":
            origin = "embedded"
        for operand in _nested_queries(query.where, boolean_operands_only=True):
            self._scope_query(operand, actor, root=root, origin=origin, using=using)
            if isinstance(operand, _RebacQuery):
                operand._rebac_check = (self, actor)
                operand._rebac_checked = False
        if query.combined_queries:
            for part in query.combined_queries:
                self._scope_query(part, actor, root=root, origin=origin, using=using)
            return False
        model = query.model
        if model is None:
            return False
        rebac_type = model_resource_type(model)
        if not rebac_type:
            return False
        if actor is None:
            # Aggregate projection is fail-closed regardless of strict mode.
            query.where = WhereNode([query.where, _ScopeWhere(children=[NothingNode()])])
            return False
        from .backends import backend

        action = self._rebac_action or model_read_action(model)
        if (
            deliver
            and query is root
            and structural.delivers(query, model, actor, action, using=using)
        ):
            # Children of parents the running prefetch admitted, where the
            # policy proves the parent's action grants theirs (proposal 0020).
            if counts := _counting(using):
                counts._no_scope[rebac_type, action, origin, "structural"] += 1
            return True
        # The scope as conditions on each row, where the setting and the policy
        # allow it (proposal 0020); the compiled id sets otherwise.
        predicate = rowscope.predicate(query, model, actor, action, using)
        if predicate is None:
            predicate = backend()._queryset_filter(
                model=model, subject=actor, action=action, using=using, origin=origin
            )
        elif counts := _counting(using):
            counts._no_scope[rebac_type, action, origin, "correlated"] += 1
        # The compiled predicate keeps the authorization clause identifiable,
        # including in Django's cloned and combined WHERE trees, so a changed
        # actor never intersects a stale scope. ``build_where`` works even on
        # a sliced query.
        restriction = query.build_where(predicate)
        query.where = WhereNode([query.where, _ScopeWhere(children=[restriction])])
        return False

    def _clone(self, **kwargs: Any) -> Self:
        # Django's private clone hook; not in django-stubs.
        clone: Self = cast(Any, super())._clone(**kwargs)
        clone._rebac_actor = self._rebac_actor
        clone._rebac_relation_actor = self._rebac_relation_actor
        clone._rebac_relation_scope = self._rebac_relation_scope
        clone._rebac_action = self._rebac_action
        clone._rebac_sudo_reason = self._rebac_sudo_reason
        clone._rebac_bypass_entry = self._rebac_bypass_entry
        clone._rebac_internal_bypass = self._rebac_internal_bypass
        clone._rebac_ambient_bypass = self._rebac_ambient_bypass
        clone._rebac_field_deny = self._rebac_field_deny
        clone._rebac_select_related_guards = self._rebac_select_related_guards
        clone._rebac_eager_scope = self._rebac_eager_scope
        clone._rebac_aggregate_scope = self._rebac_aggregate_scope
        if not self._rebac_eager_scope:
            clone._reset_scope()
        return clone

    def _merge_sanity_check(self, other: models.QuerySet[_M]) -> None:
        if not isinstance(other, RebacQuerySet):
            raise TypeError("Boolean REBAC combinations require REBAC querysets")
        super()._merge_sanity_check(other)  # type: ignore[misc]

    def _combined_scope(self, combined: models.QuerySet[_M]) -> RebacQuerySet[_M]:
        # Django's empty-query fast paths may return the right operand itself.
        # Preserve its result shape, but apply the left operand's actor policy
        # without mutating either original queryset.
        if isinstance(combined, RebacQuerySet):
            clone = combined._clone()
        else:
            # A sliced left operand makes Django combine through the unscoped
            # base manager. Keep its SQL and row shape on the configured
            # queryset, whose clone owns custom state and an empty result cache.
            clone = self._clone()
            clone._query = combined.query.chain(klass=_RebacQuery)
            clone._iterable_class = combined._iterable_class
            # Django's private projection and related-object state; not in django-stubs.
            cast(Any, clone)._fields = cast(Any, combined)._fields
            cast(Any, clone)._merge_known_related_objects(combined)
        query = clone.query
        if isinstance(query, _RebacQuery):
            query._rebac_boolean_operand = False
        clone._rebac_actor = self._rebac_actor
        clone._rebac_relation_actor = self._rebac_relation_actor
        clone._rebac_relation_scope = self._rebac_relation_scope
        clone._rebac_action = self._rebac_action
        clone._rebac_sudo_reason = self._rebac_sudo_reason
        clone._rebac_bypass_entry = self._rebac_bypass_entry
        clone._rebac_eager_scope = self._rebac_eager_scope
        clone._rebac_aggregate_scope = self._rebac_aggregate_scope
        clone._rebac_field_deny = self._rebac_field_deny
        clone._refresh_scope()
        return clone

    def _boolean_operand(self) -> Self:
        if self.query.can_filter():
            return self
        clone = self._clone()
        clone._reset_scope()
        query = clone.query
        if isinstance(query, _RebacQuery):
            query._rebac_boolean_operand = True
        return clone

    @overload
    def __and__(self, other: Self) -> Self: ...

    @overload
    def __and__(self, other: models.QuerySet[_M]) -> RebacQuerySet[_M]: ...

    def __and__(self, other: models.QuerySet[_M]) -> RebacQuerySet[_M]:
        return self._combined_scope(super().__and__(other))

    @overload
    def __or__(self, other: Self) -> Self: ...

    @overload
    def __or__(self, other: models.QuerySet[_M]) -> RebacQuerySet[_M]: ...

    def __or__(self, other: models.QuerySet[_M]) -> RebacQuerySet[_M]:
        left = self._boolean_operand()
        right = other._boolean_operand() if isinstance(other, RebacQuerySet) else other
        return self._combined_scope(super(RebacQuerySet, left).__or__(right))

    @overload
    def __xor__(self, other: Self) -> Self: ...

    @overload
    def __xor__(self, other: models.QuerySet[_M]) -> RebacQuerySet[_M]: ...

    def __xor__(self, other: models.QuerySet[_M]) -> RebacQuerySet[_M]:
        left = self._boolean_operand()
        right = other._boolean_operand() if isinstance(other, RebacQuerySet) else other
        return self._combined_scope(super(RebacQuerySet, left).__xor__(right))

    def _combinator_query(
        self, combinator: str, *other_qs: Any, all: bool = False
    ) -> RebacQuerySet[_M]:
        combined: RebacQuerySet[_M] = super()._combinator_query(combinator, *other_qs, all=all)  # type: ignore[misc]
        combined._refresh_scope()
        return combined

    def _effective_field_mode(self) -> FieldDenyMode:
        return effective_field_deny_mode(self._rebac_field_deny)

    @schema_operation
    def _guard_projected_field_reads(
        self,
        actor: SubjectRef | None,
        sudo: bool,
        *,
        expressions: dict[str, Any] | None = None,
        query: Query | None = None,
        clears_ordering: bool | None = None,
        using: str | None = None,
    ) -> None:
        """``using`` is the statement's database when this queryset is nested in another's."""
        query = self.query if query is None else query
        alias = using or self.db
        self._guard_clause_field_reads(
            actor, sudo, query=query, clears_ordering=clears_ordering, using=alias
        )
        selected = dict(query.annotation_select)
        if expressions:
            selected.update(expressions)
        # Root bypass never carries across the protected relation boundary.
        self._guard_projected_related_reads(selected, query=query)
        if actor is None or sudo:
            return
        if runtime_field_deny_mode(self._effective_field_mode()) == "allow":
            return
        for part in _selections(query):
            if part.model is None:
                continue
            if part is not query:
                computed = dict(part.annotation_select)
                columns: Iterable[Any] = part.select
                literal = _hand_written_selection(part, alias)
            elif query.combinator:
                # A combination runs its operands; of its own it adds only
                # the values computed over their rows.
                computed, columns, literal = dict(expressions or {}), (), False
            else:
                computed, columns = selected, query.select
                literal = _hand_written_selection(query, alias)
            if literal or any(_has_opaque_write_expression(v) for v in computed.values()):
                raise PermissionDenied(
                    f"Cannot select hand-written SQL on {part.model.__name__} under an actor: "
                    "it can read any column, so field read gates cannot be checked. "
                    "Read it under sudo(reason=...), or select the columns through "
                    "ORM expressions."
                )
            if part is not query and query.selected is None and part.selected is None:
                # The rows of an operand become instances of the first
                # operand's model column by column, so a gated value can land
                # in a field that is not redacted.  No layout is worked out
                # here: the operands load every field of that one model.
                plain = (
                    part.model._meta.concrete_model is self.model._meta.concrete_model
                    and part.deferred_loading == _EVERY_FIELD
                    and query.deferred_loading == _EVERY_FIELD
                )
                related = bool(part.select_related or query.select_related)
                if (not plain or related) and (
                    related or gated_read_fields(self.model) or gated_read_fields(part.model)
                ):
                    raise PermissionDenied(
                        f"Cannot combine {part.model.__name__} rows into "
                        f"{self.model.__name__} instances under field read enforcement: "
                        "the operands of a combination that returns model instances must "
                        "load every field of one model, without only(), defer() or "
                        "select_related(). Combine values() projections instead."
                    )
            for model, requested in sorted(
                _selected_gated(
                    part.model,
                    (*columns, *computed.values(), *_filtered_selection_keys(part, actor)),
                    part,
                    reader=actor,
                ).items(),
                key=lambda item: item[0]._meta.label_lower,
            ):
                hidden = _hidden_from(actor, model, requested, alias)
                if not hidden:
                    continue
                names = ", ".join(f"read__{name}" for name in hidden)
                raise PermissionDenied(
                    f"Cannot project gated field(s) {names} on {model.__name__}: "
                    "field read enforcement requires model-instance materialisation "
                    "or a projection that omits gated fields."
                )

    @schema_operation
    def _guard_clause_field_reads(
        self,
        actor: SubjectRef | None,
        sudo: bool,
        *,
        query: Query | None = None,
        clears_ordering: bool | None = None,
        using: str | None = None,
    ) -> None:
        """Refuse a query that filters, groups, orders or deduplicates on a gated column.

        First, every actor-scoped subquery the statement holds is checked, in
        this check's schema operation, whatever this query's own actor.

        The database applies the clause to the real value before redaction
        runs on the rows, so the rows matched, their number and their order
        reveal it.  An actor whose permission on the field does not depend on
        the row reads it everywhere and is not refused.
        """
        alias = using or self.db
        query = self.query if query is None else query
        for nested in _nested_queries(query):
            # One decided for another decision than the statement makes is checked
            # where the statement compiles, once decided again there.
            if not (isinstance(nested, _RebacQuery) and nested._decided_elsewhere(using=alias)):
                _check_subquery(nested, alias)
        if actor is None or sudo:
            return
        if runtime_field_deny_mode(self._effective_field_mode()) == "allow":
            return
        if query.model is None:
            return
        expressions, literal = _clause_expressions(
            query, alias, clears_ordering=clears_ordering, reader=actor
        )
        if literal:
            raise PermissionDenied(
                f"Cannot filter or order by hand-written SQL on {query.model.__name__} under an "
                "actor: it can read any column, so field read gates cannot be checked. Run it "
                "under sudo(reason=...), or filter through ORM expressions."
            )
        for model, requested in sorted(
            _selected_gated(query.model, expressions, reader=actor).items(),
            key=lambda item: item[0]._meta.label_lower,
        ):
            hidden = _hidden_from(actor, model, requested, alias)
            if hidden:
                names = ", ".join(f"read__{name}" for name in hidden)
                raise PermissionDenied(
                    f"Cannot filter or order by gated field(s) {names} on {model.__name__} under "
                    "an actor: the rows matched, their number and their order would reveal the "
                    "values. Filter on another column, or run it under sudo(reason=...)."
                )

    def _guard_display_level_clauses(self, actor: SubjectRef, allowed: Iterable[str]) -> None:
        """Refuse a to-one prefetch level that delivers display rows and filters on what they hide.

        Such a level delivers rows the actor may not read, so which of them exist must
        follow from nothing but the fields ``allowed`` names on the model's own tables,
        and its key and resource id: the relation's matching key and its declared display
        fields. A filter, grouping or deduplication on any other column, or across a
        relation, is refused, as one on a gated field is; the model's default-manager
        filters are the level's filters too. Every query nested, at any depth, in what
        decides the level's rows must read only what the actor reads, as the statement
        will compile it (``_row_query_not_read_as``): its columns are not the level's,
        but which rows it selects decides which hidden rows are delivered. A Boolean
        combination's bounded operand (Django's subquery for a sliced operand of ``|`` or
        ``^``) is refused outright: only the level's own scope, which the capture drops,
        covers it, and its filters, ordering and slice choose rows. Ordering is not
        inspected: each instance takes the one row its unique key names, so a to-one
        level's order is not observable.
        """
        alias = self.db
        model = self.model
        meta = model._meta
        identity, _ = model_identity_fields(model, resource_id_attr(model))
        names = {meta.get_field(name).name for name in allowed}
        names |= {cast(Any, meta.pk).name, identity.name}
        if next(_nested_queries(self.query.where, boolean_operands_only=True), None) is not None:
            raise PermissionDenied(
                f"Cannot deliver display rows for a {model.__name__} prefetch level that combines a "
                "sliced queryset with | or ^: Django selects that operand's rows by a subquery whose "
                "filters, ordering and slice would decide which rows the actor may not read are "
                "delivered. Combine the querysets without slicing, or run it under sudo(reason=...)."
            )
        unread = _row_query_not_read_as(_without_query_scope(self.query), actor, alias)
        if unread is not None:
            source = f" on {unread.model.__name__}" if unread.model is not None else ""
            raise PermissionDenied(
                f"Cannot filter a {model.__name__} prefetch level that delivers display rows through a "
                f"subquery{source} not read as its actor: the rows it selects would decide which rows "
                "the actor may not read are delivered. Build the subquery, and any queryset given to "
                "Prefetch(), from a RebacQuerySet (Model.objects), not a plain or base-manager "
                "queryset, and pin the same actor on it, or sudo(reason=...) or "
                "system_context(reason=...)."
            )
        columns, literal = _clause_expressions(
            self.query, alias, clears_ordering=True, reader=actor
        )
        if literal:
            raise PermissionDenied(
                f"Cannot filter a {model.__name__} prefetch level that delivers display rows by "
                "hand-written SQL: it can read any column of the rows the actor may not read."
            )
        hidden = sorted(
            {
                f"{column.target.model.__name__}.{column.target.name}"
                for column in columns
                if not (
                    column.target.name in names
                    and _column_on_model_tables(column, model)
                    and _on_own_tables(self.query, column.alias)
                )
            }
        )
        if hidden:
            raise PermissionDenied(
                f"Cannot filter, group or deduplicate a {model.__name__} prefetch level that delivers "
                f"display rows on {', '.join(hidden)}, or across a relation: which rows the actor may "
                "not read are delivered would reveal those values. The level may filter only on "
                f"these fields: {', '.join(sorted(names))}. Declare the column a display field, or "
                "run it under sudo(reason=...)."
            )

    def _guard_projected_related_reads(self, expressions: dict[str, Any], *, query: Query) -> None:
        if not self._rebac_select_related_guards:
            return
        from .relation_loading import _relation_scope, protected_lookup_prefixes

        if _relation_scope(self)[1]:
            # An ambient sudo block covers related reads with no pinned actor.
            return
        paths: set[str] = set()
        for guard in self._rebac_select_related_guards:
            first, separator, suffix = guard.partition("__")
            filtered = cast(Any, query)._filtered_relations.get(first)
            base = filtered.relation_name if filtered is not None else first
            for path, _ in protected_lookup_prefixes(self.model, base + separator + suffix):
                paths.add(path)
                if filtered is not None and (path == base or path.startswith(f"{base}__")):
                    paths.add(first + path[len(base) :])
        guarded = tuple(f"{path}__" for path in sorted(paths))
        raw_fields = getattr(self, "_fields", None)
        related = {
            field
            for field in raw_fields or ()
            if isinstance(field, str) and any(field.startswith(prefix) for prefix in guarded)
        }
        for name, expression in expressions.items():
            for column in _expression_columns(expression):
                path = _column_relation_path(query, column)
                if path in paths or any(path.startswith(prefix) for prefix in guarded):
                    related.add(name)
        if not related:
            return
        names = ", ".join(sorted(related)[:5])
        raise PermissionDenied(
            f"Cannot project related field(s) {names}: rebac_select_related() "
            "enforcement requires model-instance materialisation."
        )

    @schema_operation
    def _fetch_all(self) -> None:
        """Keep guards, SQL compilation and nested prefetches in one evaluation.

        The rows are read, stamped, prefetched, redacted and guarded aside, and
        become the result cache only once all of it has succeeded. Only the
        reader they were read for may reuse them, including an empty result.
        Django fills a prefetched related manager without a reader record.
        """
        native = cast(Any, self)
        try:
            reader = self.effective_actor(strict=True)
        except BaseException:
            # A failed resolution also releases our rows.
            self._drop_held_rows()
            raise
        if reader != self._result_cache_reader:
            self._drop_held_rows()
        if self._result_cache is not None:
            self._finish_held_rows(*reader)
            return

        query = self._apply_scope_in_place(decision=reader, executing=True, deliver=True)
        reading = self._reading(query)
        actor, sudo, *_ = cast(_Decision, cast(Any, query)._rebac_scope_for)
        self._audit_bypass_once()
        field_mode = self._effective_field_mode()
        reading._guard_projected_field_reads(actor, sudo)
        # The field gates are read before the rows, as aiterator reads them:
        # a schema that cannot be read raises here, before any row is read.
        redact = (
            actor is not None
            and not sudo
            and runtime_field_deny_mode(field_mode) != "allow"
            and bool(gated_read_fields(self.model))
        )
        # Django's own _fetch_all, with the rows stamped before their
        # prefetches run: a related manager reads the row's actor pin.
        rows: list[Any] = list(native._iterable_class(reading))
        self._stamp(rows, actor, sudo)
        # These rows are the ones this actor holds the action on: a prefetch
        # may deliver the children the policy grants with them (proposal 0020).
        admits = (
            actor is not None
            and not sudo
            and bool(model_resource_type(self.model))
            and structural.enabled()
        )
        action = self._rebac_action or model_read_action(self.model)
        if admits and actor is not None:
            # Read inside a running prefetch: the parents of its next level.
            structural.admit(actor, self.model, action, rows)
        lookups = native._prefetch_related_lookups
        prefetching = bool(lookups) and not native._prefetch_done
        if prefetching:
            if admits and actor is not None:
                with structural.delivering(actor, self.model, action, rows):
                    models.prefetch_related_objects(rows, *lookups)
            else:
                models.prefetch_related_objects(rows, *lookups)
        if redact:
            assert actor is not None
            apply_field_visibility(rows, model=self.model, actor=actor, mode=field_mode)
        self._guard_selected_related_reads(rows)
        if prefetching:
            native._prefetch_done = True
        self._rebac_visibility_applied = True
        self._result_cache_reader = (actor, sudo)
        self._result_cache = rows

    def _drop_held_rows(self) -> None:
        """Release rows held for another reader, with their prefetch and visibility state.

        A prefetched related manager's rows have no reader record and keep
        their own completion path.
        """
        if self._result_cache_reader is None:
            return
        self._result_cache = None
        self._result_cache_reader = None
        cast(Any, self)._prefetch_done = False
        self._rebac_visibility_applied = False

    def _finish_held_rows(self, actor: SubjectRef | None, sudo: bool) -> None:
        """Audit reuse and finish any rows Django's prefetch gave a related manager.

        They are redacted and guarded for the actor now, once. Rows that cannot
        be finished are not kept: the next evaluation reads them again.
        """
        self._audit_bypass_once()
        native = cast(Any, self)
        held = native._prefetch_related_lookups and not native._prefetch_done
        if not held and self._rebac_visibility_applied:
            return
        try:
            if held:
                native._prefetch_related_objects()
            if not self._rebac_visibility_applied:
                if actor is not None and not sudo:
                    apply_field_visibility(
                        self._result_cache or [],
                        model=self.model,
                        actor=actor,
                        mode=self._effective_field_mode(),
                    )
                self._guard_selected_related_reads()
                self._rebac_visibility_applied = True
        except BaseException:
            self._result_cache = None
            self._result_cache_reader = None
            native._prefetch_done = False
            raise

    @schema_operation
    def iterator(self, chunk_size: int | None = None) -> Iterator[_M]:
        """Django's ``iterator()``, finishing each chunk before Django would prefetch it.

        Rows stream in chunks. Each chunk is stamped with the queryset's actor
        before its prefetches run, so a related manager reads the pinned root
        actor, then redacted and guarded like an evaluated queryset. The actors
        are resolved when ``iterator()`` is called: consuming the chunks later,
        under another ambient actor or none, changes nothing.
        """
        native = cast(Any, self)
        if chunk_size is None:
            if native._prefetch_related_lookups:
                raise ValueError(
                    "chunk_size must be provided when using QuerySet.iterator() after "
                    "prefetch_related()."
                )
        elif chunk_size <= 0:
            raise ValueError("Chunk size must be strictly positive.")
        # Django's iterator() reads the database whether or not rows are held:
        # its scope is decided here, as any other read's. The rows are read
        # lazily, from the query decided now.
        reading = self._reading(self._apply_scope_in_place(executing=True))
        actor, sudo = self.effective_actor(strict=True)
        self._audit_bypass_once()
        reading._guard_projected_field_reads(actor, sudo)
        related = (
            self._selected_related_scope()
            if self.query.select_related or self._rebac_select_related_guards
            else None
        )
        chunked = not connections[reading.db].settings_dict.get("DISABLE_SERVER_SIDE_CURSORS")
        size = chunk_size or 2000
        rows = iter(native._iterable_class(reading, chunked_fetch=chunked, chunk_size=size))
        # The statement compiles when the first rows are read, deciding then the
        # scopes embedded in it: in the context iterator() was called in.
        return self._finished_chunks(rows, size, actor, sudo, related, copy_context())

    def _finished_chunks(
        self,
        rows: Iterator[Any],
        size: int,
        actor: SubjectRef | None,
        sudo: bool,
        related: tuple[SubjectRef | None, bool] | None,
        called: Context,
    ) -> Iterator[_M]:
        try:
            chunk = _compiling_in(called).run(lambda: list(islice(rows, size)))
            # The context is not kept past the first rows: nothing after them compiles.
            del called
            while chunk:
                self._stamp(chunk, actor, sudo, related)
                native = cast(Any, self)
                if native._prefetch_related_lookups:
                    models.prefetch_related_objects(chunk, *native._prefetch_related_lookups)
                if actor is not None and not sudo:
                    apply_field_visibility(
                        chunk, model=self.model, actor=actor, mode=self._effective_field_mode()
                    )
                self._guard_selected_related_reads(chunk, related, root_scope=(actor, sudo))
                yield from chunk
                chunk = list(islice(rows, size))
        except BaseException as error:
            # A refusal's traceback can keep this frame alive. Release even a
            # values_list() map, which has no close(), and keep the original error.
            try:
                if (close := getattr(rows, "close", None)) is not None:
                    close()
            except BaseException as failure:
                error.add_note(f"Closing the row iterator also raised {type(failure).__name__}.")
            del rows
            raise

    def _stamp(
        self,
        rows: Iterable[Any],
        actor: SubjectRef | None,
        sudo: bool,
        related: tuple[SubjectRef | None, bool] | None = None,
    ) -> None:
        """Pin the queryset's actor on its materialised rows.

        With nothing enforced the rows are still stamped with their reader: code
        that asks ``instance.actor()`` (to trust a prefetch, to record who read)
        gets the answer it gets when permissions are enforced.
        """
        if not _enforcing() and not self.is_sudo():
            # resolve() kept the reader, including an iterator's call-time actor.
            sudo = False
        for inst in rows:
            if isinstance(inst, models.Model):
                inst._rebac_loaded_bypassed = sudo  # type: ignore[attr-defined]
                if actor is not None and not sudo:
                    inst._rebac_actor = actor  # type: ignore[attr-defined]
                    inst._rebac_field_deny = self._rebac_field_deny  # type: ignore[attr-defined]
        if self.query.select_related or self._rebac_select_related_guards:
            self._guard_selected_related_reads(
                rows, related, root_scope=(actor, sudo), stamp_only=True
            )

    def _selected_related_scope(self) -> tuple[SubjectRef | None, bool]:
        if self._rebac_select_related_guards:
            from .relation_loading import _relation_scope

            return _relation_scope(self)
        # Native joins are part of the root read, including its bypass.
        return self.effective_actor(strict=True)

    def _guard_selected_related_reads(
        self,
        rows: Iterable[Any] | None = None,
        scope: tuple[SubjectRef | None, bool] | None = None,
        *,
        root_scope: tuple[SubjectRef | None, bool] | None = None,
        stamp_only: bool = False,
    ) -> None:
        """Finish native and guarded paths under their separately captured decisions."""
        from .relation_loading import (
            guard_selected_related_instances,
            hide_denied_prefetch_aliases,
            redact_selected_related_instances,
            selected_related_paths,
            stamp_selected_related_instances,
        )

        if rows is None:
            rows = self._result_cache or ()
        lookups = cast(Any, self)._prefetch_related_lookups
        if not self.query.select_related and not self._rebac_select_related_guards:
            if lookups:
                hide_denied_prefetch_aliases(rows, lookups)
            return
        actor, bypass = scope if scope is not None else self._selected_related_scope()
        root_actor, root_bypass = (
            root_scope if root_scope is not None else self.effective_actor(strict=True)
        )
        aliases = {
            name: relation.relation_name
            for name, relation in cast(Any, self.query)._filtered_relations.items()
        }
        paths = selected_related_paths(self.model, self.query.select_related, aliases=aliases)
        guarded = tuple(
            path
            for path in paths
            if any(
                path == guard or path.startswith(f"{guard}__") or guard.startswith(f"{path}__")
                for guard in self._rebac_select_related_guards
            )
        )
        native = tuple(path for path in paths if path not in guarded)
        if stamp_only or not _enforcing():
            for selected, reader, elevated, pin in (
                (native, root_actor, root_bypass, False),
                (guarded, actor, bypass, True),
            ):
                stamp_selected_related_instances(
                    rows,
                    root_model=self.model,
                    paths=selected,
                    actor=reader,
                    mode=self._effective_field_mode(),
                    aliases=aliases,
                    pin=pin,
                    bypass=elevated and (_enforcing() or self.is_sudo()),
                )
            return
        if (root_actor, root_bypass) == (actor, bypass):
            native, guarded = paths, ()
        for selected, reader, elevated in (
            (native, root_actor, root_bypass),
            (guarded, actor, bypass),
        ):
            if selected and reader is not None and not elevated:
                redact_selected_related_instances(
                    rows,
                    root_model=self.model,
                    paths=selected,
                    actor=reader,
                    mode=self._effective_field_mode(),
                    aliases=aliases,
                )
        guard_selected_related_instances(
            rows,
            root_model=self.model,
            paths=self._rebac_select_related_guards,
            actor=actor,
            bypass=bypass,
            mode=self._effective_field_mode(),
            aliases=aliases,
        )
        if lookups:
            hide_denied_prefetch_aliases(rows, lookups)

    # ----- Async iteration: Django's aiterator bypasses the sync overrides -----

    def aiterator(self, chunk_size: int = 2000) -> AsyncIterator[_M]:
        """Async variant of :meth:`iterator` that preserves REBAC scoping.

        Django's ``QuerySet.aiterator`` builds the row iterable directly rather
        than routing through the (overridden) sync ``iterator`` / ``_fetch_all``
        path, so without this override an ``async for`` over ``aiterator()``
        would bypass actor scoping entirely — an unscoped read. We apply the
        same scope filter, actor stamping, field-visibility redaction, and
        ``rebac_select_related`` guards as the sync path, running the
        DB-touching steps off the event loop via ``sync_to_async`` (same
        posture as the rest of the async surface, which Django itself wraps in
        ``sync_to_async`` around our sync overrides).

        Every other async ORM method (``aget`` / ``acount`` / ``aexists`` /
        ``afirst`` / ``aupdate`` / ``adelete`` / ``acreate`` / ``__aiter__`` /
        ``ain_bulk`` / …) is a ``sync_to_async`` wrapper around the sync method
        we already override, so it inherits scoping for free — only
        ``aiterator`` and :meth:`aggregate` need explicit handling.
        """
        if chunk_size <= 0:
            raise ValueError("Chunk size must be strictly positive.")
        # The actors are resolved now, where aiterator() is called: the chunks
        # may be consumed later, under another ambient actor or none.
        decision = self.effective_actor(strict=True)
        related = (
            self._selected_related_scope()
            if self.query.select_related or self._rebac_select_related_guards
            else None
        )
        return self._aiterate(chunk_size, decision, related, copy_context())

    async def _aiterate(
        self,
        chunk_size: int,
        decision: tuple[SubjectRef | None, bool],
        related: tuple[SubjectRef | None, bool] | None,
        called: Context,
    ) -> AsyncIterator[_M]:
        actor, sudo = decision
        native = cast(Any, self)
        lookups = native._prefetch_related_lookups
        field_mode = self._effective_field_mode()
        generator: Iterator[Any] = iter(())

        @schema_operation
        def first_slice() -> tuple[bool, list[Any]]:
            # Everything up to the first rows is decided where aiterator() was
            # called, as iterator() decides it at its call: the scope, the audit,
            # the guards (which decide the querysets embedded in the statement) and
            # the statement, compiled at the first step of Django's sync generator.
            # One worker thread: DB-backed schemas refresh at operation boundaries,
            # so field discovery and the guards share the scope's thread.
            nonlocal generator
            reading = self._reading(self._apply_scope_in_place(decision=decision, executing=True))
            reading._guard_projected_field_reads(actor, sudo)
            redact = (
                actor is not None
                and not sudo
                and runtime_field_deny_mode(field_mode) != "allow"
                and bool(gated_read_fields(self.model))
            )
            chunked = not connections[reading.db].settings_dict.get("DISABLE_SERVER_SIDE_CURSORS")
            # Django's own async iteration: the sync generator, stepped in a worker
            # thread a chunk at a time.
            generator = iter(
                native._iterable_class(reading, chunked_fetch=chunked, chunk_size=chunk_size)
            )
            return redact, list(islice(generator, chunk_size))

        def next_slice() -> list[Any]:
            return list(islice(generator, chunk_size))

        async def finish(rows: list[Any]) -> None:
            # Stamped before their prefetches: a related manager reads the
            # pinned root actor, as in _fetch_all and iterator().
            self._stamp(rows, actor, sudo, related)
            if lookups:
                await models.aprefetch_related_objects(rows, *lookups)
            if redact:
                assert actor is not None
                await sync_to_async(apply_field_visibility)(
                    rows, model=self.model, actor=actor, mode=field_mode
                )
            if related is not None or lookups:
                await sync_to_async(self._guard_selected_related_reads)(
                    rows, related, root_scope=decision
                )

        try:
            redact, chunk = await sync_to_async(_compiling_in(called).run)(first_slice)
            # The context is not kept past the first rows: nothing after them compiles.
            del called
            while chunk:
                await finish(chunk)
                for row in chunk:
                    yield row
                if len(chunk) < chunk_size:
                    break
                chunk = await sync_to_async(next_slice)()
        except BaseException as error:
            # Includes cancellation and GeneratorExit from aclose(). Resolve
            # the iterator in the worker, after any in-flight first slice.
            def close() -> None:
                nonlocal generator
                # A plain values_list() map must also be released on this thread.
                rows = generator
                del generator
                if (close_rows := getattr(rows, "close", None)) is not None:
                    close_rows()

            try:
                await sync_to_async(close, thread_sensitive=True)()
            except BaseException as failure:
                error.add_note(f"Closing the row iterator also raised {type(failure).__name__}.")
            raise

    # Django can answer these directly from the cache, without calling _fetch_all.

    # Django's signature (``i`` / ``s``), so the override stays compatible.
    @overload
    def __getitem__(self, i: int) -> _M: ...

    @overload
    def __getitem__(self, s: slice) -> Self: ...

    def __getitem__(self, *args: Any, **kwargs: Any) -> Any:
        if self._result_cache is not None:
            self._fetch_all()
        return super().__getitem__(*args, **kwargs)

    def contains(self, obj: models.Model) -> bool:
        if self._result_cache is not None:
            self._fetch_all()
        return super().contains(obj)

    @schema_operation
    def count(self) -> int:
        if self._result_cache is not None:
            self._fetch_all()
            return len(self._result_cache)
        reading = self._reading(self._apply_scope_in_place(executing=True))
        # Django keeps the ordering of a sliced query.
        self._audit_bypass_once()
        reading._guard_counted_reads(*self.effective_actor(strict=True), clears_ordering=False)
        return super(RebacQuerySet, reading).count()

    @schema_operation
    def exists(self) -> bool:
        if self._result_cache is not None:
            self._fetch_all()
            return bool(self._result_cache)
        reading = self._reading(self._apply_scope_in_place(executing=True))
        self._audit_bypass_once()
        reading._guard_counted_reads(*self.effective_actor(strict=True), clears_ordering=True)
        return super(RebacQuerySet, reading).exists()

    def _guard_counted_reads(
        self, actor: SubjectRef | None, sudo: bool, *, clears_ordering: bool
    ) -> None:
        """A count or an existence test reads what the query filters on, and the
        selected values only when its rows are distinct, grouped or combined."""
        query = self.query
        if query.distinct or query.group_by is not None or query.combinator:
            self._guard_projected_field_reads(actor, sudo, clears_ordering=clears_ordering)
        else:
            self._guard_clause_field_reads(actor, sudo, clears_ordering=clears_ordering)

    @schema_operation
    def aggregate(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        """Aggregate over the actor's scope, not the whole table.

        Django computes ``aggregate`` against ``self.query`` directly, so it
        never triggers ``_fetch_all`` / ``iterator``. Without scoping the WHERE
        clause first, ``SomeModel.objects.as_user(u).aggregate(Count("pk"))``
        would summarise rows ``u`` cannot read (and ``aaggregate`` — a
        ``sync_to_async`` wrapper around this method — would leak the same way).
        Applying scope here fixes both surfaces.
        """
        reading = self._reading(self._apply_scope_in_place(executing=True))
        actor, sudo = self.effective_actor(strict=True)
        self._audit_bypass_once()
        if self._rebac_select_related_guards or (
            actor is not None
            and not sudo
            and runtime_field_deny_mode(self._effective_field_mode()) != "allow"
        ):
            query = reading.query.clone()
            expressions = {
                f"aggregate_{index}": expression.resolve_expression(query)
                for index, expression in enumerate((*args, *kwargs.values()))
                if callable(getattr(expression, "resolve_expression", None))
            }
            reading._guard_projected_field_reads(
                actor, sudo, expressions=expressions, query=query, clears_ordering=False
            )
        return super(RebacQuerySet, reading).aggregate(*args, **kwargs)

    # ----- Write ops: enforce all-or-nothing -----

    def create(self, **kwargs: Any) -> _M:
        """Construct an instance and persist it through ``insert()``."""
        reverse_one_to_one_fields = frozenset(kwargs).intersection(
            self.model._meta._reverse_one_to_one_field_names  # type: ignore[attr-defined]
        )
        if reverse_one_to_one_fields:
            raise ValueError(
                "The following fields do not exist in this model: "
                + ", ".join(sorted(reverse_one_to_one_fields))
            )
        return self.insert(self.model(**kwargs))

    def insert(self, obj: _M) -> _M:
        """Persist a prepared, unsaved instance on this queryset's database.

        This is the seam for callers that prepare instances before persistence,
        such as GraphQL mutation resolvers and forms. Domain factories that
        must run for every insert override this queryset method, not ``create``
        on the manager, so kwargs and prepared-instance creation converge here.
        The save_base owner remains the sole create authorization gate.

        Queryset scope owns the write: any actor or sudo pinned on ``obj``
        itself is replaced by this queryset's actor and sudo reason. A prepared
        instance that carries its own scope saves through ``instance.save()``
        or ``Model.objects.with_actor(actor).insert(obj)``. This public verb is
        unrelated to Django's private bulk ``QuerySet._insert``.
        """
        self._rebac_bypass_entry.require_writable()
        if type(obj) is not self.model:
            raise TypeError(
                f"{self.model.__name__}.insert() accepts only exact "
                f"{self.model.__name__} instances; got {type(obj).__name__}."
            )
        if not obj._state.adding:
            raise ValueError(f"{self.model.__name__}.insert() requires an unsaved instance.")
        self._for_write = True
        if obj._state.db is not None and obj._state.db != self.db:
            raise ValueError(
                f"{self.model.__name__}.insert() cannot insert an instance bound to "
                f"database {obj._state.db!r} on database {self.db!r}."
            )
        from .mixins import insertion_scope

        actor, unscoped = self.effective_actor(strict=True)
        self._audit_bypass_once()
        obj._rebac_actor = actor  # type: ignore[attr-defined]
        obj._rebac_sudo_reason = None  # type: ignore[attr-defined]
        with insertion_scope(obj, actor, unscoped):
            obj.save(force_insert=True, using=self.db)
        obj._rebac_loaded_bypassed = unscoped and (_enforcing() or self.is_sudo())  # type: ignore[attr-defined]
        return obj

    def get_or_create(
        self, defaults: Mapping[str, Any] | None = None, **kwargs: Any
    ) -> tuple[_M, bool]:
        """Django's, owning the denial audit of the save it makes.

        Django creates the row in a transaction of its own, which a refusal
        rolls back: the refusal is recorded once that has unwound.
        """
        from .audit import audit_denials

        self._rebac_bypass_entry.require_writable()
        with audit_denials():
            return super().get_or_create(defaults, **kwargs)

    get_or_create.alters_data = True  # type: ignore[attr-defined]

    def update_or_create(
        self,
        defaults: Mapping[str, Any] | None = None,
        create_defaults: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> tuple[_M, bool]:
        """Django's, owning the denial audit of the save it makes (see ``get_or_create``)."""
        from .audit import audit_denials

        self._rebac_bypass_entry.require_writable()
        with audit_denials():
            return super().update_or_create(defaults, create_defaults, **kwargs)

    update_or_create.alters_data = True  # type: ignore[attr-defined]

    def bulk_create(
        self,
        objs: Iterable[_M],
        batch_size: int | None = None,
        ignore_conflicts: bool = False,
        update_conflicts: bool = False,
        update_fields: Collection[str] | None = None,
        unique_fields: Collection[str] | None = None,
    ) -> list[_M]:
        from .audit import audit_denials
        from .watch import model_write

        self._rebac_bypass_entry.require_writable()
        self._for_write = True
        with audit_denials(), model_write(model=self.model, using=self.db):
            return self._rebac_bulk_create(
                list(objs),
                batch_size,
                ignore_conflicts,
                update_conflicts,
                update_fields,
                unique_fields,
            )

    def _rebac_bulk_create(
        self,
        objs: Iterable[_M],
        batch_size: int | None = None,
        ignore_conflicts: bool = False,
        update_conflicts: bool = False,
        update_fields: Collection[str] | None = None,
        unique_fields: Collection[str] | None = None,
    ) -> list[_M]:
        """Authorize inserts before Django's signal-free bulk path runs."""

        self._for_write = True
        candidates = list(objs)
        for candidate in candidates:
            if type(candidate) is not self.model:
                raise TypeError(
                    f"{self.model.__name__}.bulk_create() accepts only exact "
                    f"{self.model.__name__} instances; got {type(candidate).__name__}."
                )
        from .watch import gate_policy

        policy = gate_policy(self.db)
        lineages = policy.lineages_for(self.model) if policy is not None else ()
        if (
            update_conflicts
            and update_fields
            and policy is not None
            and policy.lineages_for(self.model, update_fields)
            and not connections[self.db].features.can_return_rows_from_bulk_insert
        ):
            from .errors import LineageValidationError

            raise LineageValidationError(
                "lineage: conflicting bulk inserts require returned row keys"
            )
        for lineage in lineages:
            lineage.validate_written(using=self.db, instances=candidates)
        actor, unscoped = self.effective_actor(strict=True)
        self._audit_bypass_once()
        from .signals import _gate_backed_rows

        _gate_backed_rows(candidates, using=self.db, actor=actor, bypass=unscoped)
        rebac_type = model_resource_type(self.model)
        if not unscoped and rebac_type:
            if actor is None:
                raise MissingActorError(
                    f"{self.model.__name__}.bulk_create() called with no actor."
                )
            from .preflight import _check_new_model

            for candidate in candidates:
                result = _check_new_model(candidate, subject=actor, using=self.db)
                if not result.allowed:
                    raise PermissionDenied(
                        f"Denied: {actor} cannot create a proposed {rebac_type} row.",
                        actor=actor,
                        action="create",
                        resource=ObjectRef(rebac_type, ""),
                    )
        if update_conflicts and not unscoped and rebac_type:
            raise PermissionDenied(
                "Actor-scoped bulk_create(update_conflicts=True) cannot check write "
                "permissions on conflicting rows. Use checked saves or explicit sudo.",
                actor=actor,
                action="write",
                resource=ObjectRef(rebac_type, ""),
            )
        rows = super().bulk_create(
            candidates,
            batch_size=batch_size,
            ignore_conflicts=ignore_conflicts,
            update_conflicts=update_conflicts,
            update_fields=update_fields,
            unique_fields=unique_fields,
        )
        for lineage in lineages:
            lineage.validate_written([row.pk for row in rows if row.pk is not None], using=self.db)
        for row in rows:
            row._rebac_loaded_bypassed = unscoped and (_enforcing() or self.is_sudo())  # type: ignore[attr-defined]
            if actor is not None and not unscoped:
                row._rebac_actor = actor  # type: ignore[attr-defined]
                row._rebac_sudo_reason = None  # type: ignore[attr-defined]
        return rows

    def update(self, **kwargs: Any) -> int:
        from .audit import audit_denials
        from .field_backing import update_lineage_paths
        from .signals import _gate_backed_update
        from .watch import by_key, gate_policy, model_write, refuse_moving_edges, statement_keys

        self._rebac_bypass_entry.require_writable()
        if self.query.combinator or self.query.is_sliced:
            # Django refuses these before it reads a row.
            return super().update(**kwargs)
        self._for_write = True
        with (
            audit_denials(),
            model_write(model=self.model, using=self.db, names=kwargs) as watched,
        ):
            actor, bypass = self.effective_actor(strict=True)
            self._audit_bypass_once()
            if bypass or not (watched or model_resource_type(self.model)):
                written = self._rebac_update(**kwargs)
                self._result_cache_reader = None
                return written
            if self.query.distinct_fields:
                # Django's UPDATE writes every matching row; DISTINCT ON would
                # select one per value, so the rows checked would not be the
                # rows written.  Django refuses it for delete() as well.
                raise TypeError("Cannot call update() after .distinct(*fields) under an actor.")
            # Before any row is selected: a refusal must not depend on a match.
            with self._refusing(actor, "write"):
                refuse_moving_edges(gate_policy(self.db), self.model, kwargs)
                self._guard_clause_field_reads(actor, bypass, query=self._update_query())
            # The statement acts on the rows the actor's scope admits: exactly
            # those are gated and written, by key.
            keys = statement_keys(
                self._rows_in_scope(self._writing_actor(actor), reason="rebac.write.rows")
            )
            # Every part is decided before any is written; a watched part
            # writes the values its gate decided on (``_gate_backed_update``).
            writer = self._writing_actor(actor)
            parts = []
            for chunk, rows in by_key(self, keys, values=kwargs):
                if model_resource_type(self.model):
                    with rows._refusing(actor, "write"):
                        rows._guard_bulk_action(writer, "write")
                        rows._guard_bulk_field_writes(writer, kwargs)
                        rows._guard_bulk_expression_reads(writer, kwargs)
                values = (
                    _gate_backed_update(rows, kwargs, keys=chunk, actor=actor)
                    if watched
                    else kwargs
                )
                parts.append((rows, values))
            written = update_lineage_paths(
                self, kwargs, partial(models.QuerySet.update, **kwargs), keys=keys, parts=parts
            )
            self._result_cache = None
            self._result_cache_reader = None
            return written

    def bulk_update(
        self, objs: Iterable[_M], fields: Iterable[str], batch_size: int | None = None
    ) -> int:
        from .audit import audit_denials
        from .watch import model_write

        self._rebac_bypass_entry.require_writable()
        self._for_write = True
        # Django dispatches batches through update(); this outer owner keeps
        # all batches in one transaction.
        field_names = tuple(fields)
        with (
            audit_denials(),
            model_write(model=self.model, using=self.db, names=field_names),
        ):
            return super().bulk_update(objs, field_names, batch_size=batch_size)

    def _update_query(self) -> Query:
        """The query an ``UPDATE`` reads: an explicit ordering stays (MySQL emits
        it, so the order of the writes, and which one fails a unique constraint
        first, follows it); a model's default ordering does not."""
        query = self.query.clone()
        query.default_ordering = False
        return query

    def _rebac_update(self, **kwargs: Any) -> int:
        from .field_backing import update_lineage_paths
        from .watch import gate_policy, refuse_moving_edges

        def write(rows: RebacQuerySet[_M]) -> int:
            # The receiver can be a selected clone, rather than this queryset.
            return super(RebacQuerySet, rows).update(**kwargs)  # noqa: UP008

        actor, sudo = self.effective_actor(strict=True)
        self._audit_bypass_once()
        if sudo:
            return update_lineage_paths(self, kwargs, write)
        with self._refusing(actor, "write"):
            refuse_moving_edges(gate_policy(self.db), self.model, kwargs)
            self._guard_clause_field_reads(actor, sudo, query=self._update_query())
            rebac_type = model_resource_type(self.model)
            if rebac_type:
                self._guard_bulk_action(actor, "write")  # type: ignore[arg-type]
                # Per-field write gates — same all-or-nothing semantics as the
                # resource-level write check above. For each kwarg whose field
                # has a ``write__<f>`` permission declared, every affected row
                # must also pass that check.
                self._guard_bulk_field_writes(actor, kwargs)  # type: ignore[arg-type]
                self._guard_bulk_expression_reads(actor, kwargs)  # type: ignore[arg-type]
        return update_lineage_paths(self, kwargs, write)

    def delete(self) -> tuple[int, dict[str, int]]:
        from .audit import audit_denials
        from .watch import by_key, model_write, statement_keys

        self._rebac_bypass_entry.require_writable()
        if (
            self.query.combinator
            or self.query.is_sliced
            or self.query.distinct_fields
            or getattr(self, "_fields", None) is not None
        ):
            # Django refuses these before it reads a row.
            return super().delete()
        self._for_write = True
        with audit_denials(), model_write(model=self.model, using=self.db):
            from .mixins import delete_collected, deletion_owner

            actor, unscoped = self.effective_actor(strict=True)
            self._audit_bypass_once()
            with self._refusing(actor, "delete"):
                self._guard_clause_field_reads(actor, unscoped, clears_ordering=True)
            if unscoped or not model_resource_type(self.model):
                with deletion_owner(self, self.db, actor, unscoped):
                    result = delete_collected(self, origin=self, using=self.db)
                    self._result_cache_reader = None
                    return result
            # The statement acts on the rows the actor's scope admits: exactly
            # those are checked and deleted, by key.  The rows a cascade
            # reaches are checked by the collector, one batch per model.
            actor = self._writing_actor(actor)
            keys = statement_keys(self._rows_in_scope(actor, reason="rebac.delete.rows"))
            parts = [rows for _, rows in by_key(self, keys)]
            for rows in parts:
                rows._guard_bulk_action(actor, "delete")
            deleted: Counter[str] = Counter()
            for rows in parts:
                with deletion_owner(rows, self.db, actor, unscoped):
                    deleted.update(delete_collected(rows, origin=rows, using=self.db)[1])
            self._result_cache = None
            self._result_cache_reader = None
            return sum(deleted.values()), dict(deleted)

    def _guard_bulk_action(self, actor: SubjectRef, action: str) -> None:
        from .backends import backend

        rebac_type = model_resource_type(self.model)
        if not rebac_type:
            return
        # Pre-fetch ids in scope, intersect with allowed.
        affected = self._affected_resource_ids_for_guard()
        if not affected:
            return
        allowed = set(
            held_ids(
                backend(),
                origin="other",
                subject=actor,
                action=action,
                model=self.model,
                resource_ids=affected,
                using=self.db,
            )
        )
        denied = affected - allowed
        if denied:
            raise PermissionDenied(
                f"Bulk {action}: row outside actor scope. Bulk operations are all-or-nothing.",
                actor=actor,
                action=action,
                resource=ObjectRef(rebac_type, min(denied)),
            )

    def _refusing(self, actor: SubjectRef | None, action: str) -> AbstractContextManager[None]:
        """Names a refusal of this statement by a guard that names none.

        The statement is refused for ``actor`` as a whole, on no single row:
        the resource is the model's type with the empty id.
        """
        from .audit import naming_denial

        rebac_type = model_resource_type(self.model)
        return naming_denial(actor, action, ObjectRef(rebac_type, "") if rebac_type else None)

    def _guard_bulk_field_writes(self, actor: SubjectRef, kwargs: dict[str, Any]) -> None:
        """Per-field write enforcement for bulk ``QuerySet.update()``.

        Mirrors the per-field gate run in ``RebacMixin.save_base``: for each
        ``f`` in ``kwargs`` whose resource type declares a permission
        named ``write__<f>``, every row in the current scope must pass
        that check too — same all-or-nothing semantics as the
        resource-level check. Any denied row aborts the whole update.
        """
        from .backends import backend
        from .schema.walker import field_gated_actions

        rebac_type = model_resource_type(self.model)
        if not rebac_type:
            return
        definition = backend_schema().get_definition(rebac_type)
        if definition is None:
            return
        declared = field_gated_actions(definition, "write")
        if not declared:
            return

        affected = self._affected_resource_ids_for_guard()
        if not affected:
            return

        meta = self.model._meta
        for raw_name in kwargs.keys():
            # Normalise FK attname → field.name so ``write__folder`` matches
            # an ``update(folder_id=...)`` call.
            try:
                field = meta.get_field(raw_name)
                field_name = field.name
            except FieldDoesNotExist:
                field_name = raw_name
            action = f"write__{field_name}"
            if action not in declared:
                continue
            allowed = set(
                held_ids(
                    backend(),
                    origin="other",
                    subject=actor,
                    action=action,
                    model=self.model,
                    resource_ids=affected,
                    using=self.db,
                )
            )
            denied = affected - allowed
            if denied:
                raise PermissionDenied(
                    f"Bulk {action}: row outside actor scope. Bulk operations are all-or-nothing.",
                    actor=actor,
                    action=action,
                    resource=ObjectRef(rebac_type, min(denied)),
                )

    def _guard_bulk_expression_reads(self, actor: SubjectRef, kwargs: dict[str, Any]) -> None:
        gated = gated_read_fields(self.model)
        rebac_type = model_resource_type(self.model)
        assert rebac_type is not None
        query = self.query.clone()
        resolved_values = [
            value.resolve_expression(query)
            if callable(getattr(value, "resolve_expression", None))
            else value
            for value in kwargs.values()
        ]
        if gated and any(_has_opaque_write_expression(value) for value in resolved_values):
            raise PermissionDenied(
                "Write expression has opaque SQL over a model with gated fields.",
                actor=actor,
                action="write",
                resource=ObjectRef(rebac_type, ""),
            )
        if runtime_field_deny_mode(self._effective_field_mode()) == "allow":
            return
        from .backends import backend

        required: set[str] = set()
        for resolved in resolved_values:
            if _has_gated_subquery(resolved):
                raise PermissionDenied(
                    "Write expression reads a subquery over gated fields.",
                    actor=actor,
                    action="write",
                    resource=ObjectRef(rebac_type, ""),
                )
            required.update(
                column.target.name
                for column in _expression_columns(resolved)
                if _column_on_model_tables(column, self.model) and column.target.name in gated
            )
        if not required:
            return
        affected = self._affected_resource_ids_for_guard()
        for field_name in sorted(required):
            allowed = set(
                held_ids(
                    backend(),
                    origin="other",
                    subject=actor,
                    action=f"read__{field_name}",
                    model=self.model,
                    resource_ids=affected,
                    using=self.db,
                )
            )
            denied = affected - allowed
            if denied:
                raise PermissionDenied(
                    f"Bulk write expression reads denied field read__{field_name}.",
                    actor=actor,
                    action=f"read__{field_name}",
                    resource=ObjectRef(rebac_type, min(denied)),
                )

    def _rows_in_scope(self, actor: SubjectRef, *, reason: str) -> Self:
        """The statement's rows the queryset's scope admits for ``actor``, read
        without the actor's other checks.

        A bulk write under an actor acts on these rows only, the rows
        ``count()`` counts: a row outside the scope is not part of it, so a
        refusal never depends on a row the actor cannot read.
        """
        rows = self._system_capture(reason=reason)
        # The scope stays through the clones that read the keys, on one database.
        rows._rebac_eager_scope = "other"
        cast(Any, rows)._db = rows.db
        query = _without_query_scope(rows.query)
        rows._scope_query(query, actor, origin="other")
        # Recorded as the capture's own decision, a bypass, which its pin keeps
        # the same: the evaluations that read the keys find their scope decided
        # and keep the actor's scope. Were it decided again (it cannot be), the
        # keys would be read unscoped, and the bulk guards would refuse the rows
        # outside the actor's scope: a refusal, never a wider write.
        actor_, bypass = rows.effective_actor(strict=True)
        cast(Any, query)._rebac_scope_for = _Decision(actor_, bypass, rows.db, "other")
        rows._query = query
        return rows

    def _writing_actor(self, actor: SubjectRef | None) -> SubjectRef:
        """The actor a scoped bulk write acts for; a scope with none (an
        aggregate scope outside any actor) writes nothing and raises."""
        if actor is None:
            raise MissingActorError(
                f"Bulk write on {self.model.__name__} without an actor. "
                "Use .with_actor(actor) or .sudo(reason='...')."
            )
        return actor

    def _affected_resource_ids_for_guard(self) -> set[str]:
        """Scan the statement's rows without read-scoping the guard itself: under
        an actor the statement holds only the rows in scope (``_rows_in_scope``)."""
        attr = resource_id_attr(self.model)
        scan = self._system_capture(reason="rebac.bulk-guard")
        return {str(v) for v in scan.values_list(attr, flat=True)}


_RebacManagerBase = models.Manager.from_queryset(RebacQuerySet)


# django-stubs synthesizes a generic manager base; Pyright has no Django plugin.
class RebacManager[M: models.Model](_RebacManagerBase[M]):  # pyright: ignore[reportInvalidTypeArguments]
    """Manager backed by `RebacQuerySet`.

    Built via ``from_queryset`` so the custom queryset methods (and any
    subclass supplied through ``RebacManager.from_queryset(...)``) are
    copied onto the manager. Actor verbs preserve the manager's concrete
    model parameter through queryset chains.
    """

    # Runtime only, so type checkers see Django's own getter and the Django
    # plugin's typing of it for a ``from_queryset`` manager; a declared
    # override would replace that typing for every such manager. The body is
    # the typed ``_pinned``.
    if not TYPE_CHECKING:

        def get_queryset(self):
            return self._pinned(super().get_queryset())

    def _pinned(self, queryset: RebacQuerySet[M]) -> RebacQuerySet[M]:
        """Give a related manager's fresh queryset its source instance's actor pin."""
        from .mixins import RebacMixin

        instance = getattr(self, "instance", None)
        if isinstance(instance, RebacMixin) and hasattr(self, "core_filters"):
            queryset._rebac_relation_actor = instance.actor()
            queryset._rebac_relation_scope = True
        return queryset

    # Static declarations for checkers without Django's from_queryset plugin.
    # Runtime dispatch remains Django's native generated queryset methods.
    if TYPE_CHECKING:

        def with_actor(self, actor: ActorLike | None) -> RebacQuerySet[M]: ...

        def as_user(self, user: Any) -> RebacQuerySet[M]: ...

        def as_agent(self, agent: Any, *, on_behalf_of: Any | None = None) -> RebacQuerySet[M]: ...

        def with_action(self, action: str) -> RebacQuerySet[M]: ...

        def on_field_deny(self, mode: FieldDenyMode) -> RebacQuerySet[M]: ...

        def for_write(self) -> RebacQuerySet[M]: ...

        def readable(self, field: str) -> models.Expression: ...

        def rebac_select_related(self, *fields: Any) -> RebacQuerySet[M]: ...

        def rebac_prefetch_related(self, *lookups: Any) -> RebacQuerySet[M]: ...

        def sudo(self, *, reason: str) -> RebacQuerySet[M]: ...

        def system_context(self, *, reason: str) -> RebacQuerySet[M]: ...

        def sudo_reason(self) -> str | None: ...

        def scoped(self) -> RebacQuerySet[M]: ...

        def scoped_for_aggregate(self) -> RebacQuerySet[M]: ...

        def scoped_for_write(self, *, reason: str) -> RebacQuerySet[M]: ...

        def actor(self) -> SubjectRef | None: ...

        def is_sudo(self) -> bool: ...

        def effective_actor(self, *, strict: bool = False) -> tuple[SubjectRef | None, bool]: ...

        def insert(self, obj: M) -> M: ...


class TrackedQuerySet[T: models.Model](models.QuerySet[T]):
    """Owning queryset without actor scoping, also used by both base managers."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        query = self.query
        if type(query) is Query:
            # A REBAC subquery that Django resolves only while compiling (an
            # ORDER BY expression) audits with this statement's execution, and
            # rendering it alone audits nothing.
            query.__class__ = _BypassAuditQuery

    def update(self, **kwargs: Any) -> int:
        """Django's, gating a statement that writes a column the policy reads.

        An automatically created through table is always gated: a pair it
        writes needs ``write`` on its owner. The ambient actor decides; a
        related manager's pin reaches here as that actor
        (``signals._wrap_related_fk_writes``). The statement's primary keys
        are selected first and exactly those rows are gated and written. A
        resource row whose watched column changes is a resource whose edges
        change, so it needs its own ``write`` as well.
        """
        from .actors import bypassing
        from .audit import audit_denials, naming_denial
        from .field_backing import update_lineage_paths
        from .signals import _check_edge_writes, _gate_backed_update
        from .watch import by_key, gate_policy, model_write, refuse_moving_edges, statement_keys

        def write(rows: TrackedQuerySet[T]) -> int:
            return super(TrackedQuerySet, rows).update(**kwargs)  # noqa: UP008

        if self.query.is_sliced or self.query.combinator:
            # Preserve Django's refusal before selecting or validating any row.
            return super().update(**kwargs)
        self._for_write = True
        with audit_denials(), model_write(model=self.model, using=self.db, names=kwargs) as watched:
            if bypassing() or not (watched or self.model._meta.auto_created):
                return update_lineage_paths(self, kwargs, write)
            # Not strict yet: a statement whose rows need no gate needs no actor.
            actor, bypass = resolve(
                mode="ambient", strict=False, subject_label="Backed relation write"
            )
            if bypass:
                return update_lineage_paths(self, kwargs, write)
            policy = gate_policy(self.db)
            edge_type = model_resource_type(self.model)
            with naming_denial(actor, "write", ObjectRef(edge_type, "") if edge_type else None):
                refuse_moving_edges(policy, self.model, kwargs)
            moved = edge_type if watched else None
            if policy is None or (moved is not None and not policy.gates_edges(moved)):
                moved = None
            keys = statement_keys(self)
            parts = []
            for chunk, rows in by_key(self, keys, values=kwargs):
                if moved is not None and chunk:
                    if actor is None:
                        # Strict mode raises here: the moved rows need an actor.
                        actor, _ = resolve(
                            mode="ambient", strict=True, subject_label="Backed relation write"
                        )
                    assert actor is not None
                    ids = {
                        str(value)
                        for value in self.model._base_manager.using(self.db)
                        .filter(pk__in=chunk)
                        .values_list(resource_id_attr(self.model), flat=True)
                    }
                    if ids:
                        _check_edge_writes(actor, moved, ids, using=self.db, bulk=True)
                parts.append((rows, _gate_backed_update(rows, kwargs, keys=chunk, actor=actor)))
            return update_lineage_paths(self, kwargs, write, keys=keys, parts=parts)

    def delete(self) -> tuple[int, dict[str, int]]:
        """Django's, through the collection owner (``mixins.delete_collected``).

        The collection's backed-edge gate decides on every row it removes or
        updates, under the ambient actor. A ``RebacMixin`` model's base
        manager deletes without the ``delete`` check, as Django's
        infrastructure does; a tracked root's cascade keeps it.
        """
        from .audit import audit_denials
        from .mixins import RebacMixin, delete_collected, deletion_owner
        from .watch import model_write

        self._for_write = True
        actor, unscoped = resolve(mode="ambient", strict=False, subject_label="Tracked delete")
        with (
            audit_denials(),
            model_write(model=self.model, using=self.db),
            deletion_owner(
                self,
                self.db,
                actor,
                unscoped,
                checks_delete=not issubclass(self.model, RebacMixin),
            ),
        ):
            return delete_collected(self, origin=self, using=self.db)

    def get_or_create(
        self, defaults: Mapping[str, Any] | None = None, **kwargs: Any
    ) -> tuple[T, bool]:
        """Django's, owning the denial audit of the save it makes.

        Django creates the row in a transaction of its own, which a refusal
        rolls back: the refusal is recorded once that has unwound.
        """
        from .audit import audit_denials

        with audit_denials():
            return super().get_or_create(defaults, **kwargs)

    get_or_create.alters_data = True  # type: ignore[attr-defined]

    def update_or_create(
        self,
        defaults: Mapping[str, Any] | None = None,
        create_defaults: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> tuple[T, bool]:
        """Django's, owning the denial audit of the save it makes (see ``get_or_create``)."""
        from .audit import audit_denials

        with audit_denials():
            return super().update_or_create(defaults, create_defaults, **kwargs)

    update_or_create.alters_data = True  # type: ignore[attr-defined]

    def bulk_create(
        self,
        objs: Iterable[T],
        batch_size: int | None = None,
        ignore_conflicts: bool = False,
        update_conflicts: bool = False,
        update_fields: Collection[str] | None = None,
        unique_fields: Collection[str] | None = None,
    ) -> list[T]:
        """Django's, gating the backed edges of the rows it inserts.

        Every row is gated as an insert of its watched columns, under the
        ambient actor (a ``RebacMixin`` row's own pin). An upsert whose
        ``update_fields`` name a watched column is refused unless bypassed:
        the inserted row cannot name the stored edge it would replace. A
        ``RebacMixin`` model's base manager checks no ``create``, as Django's
        infrastructure writes.
        """
        from .actors import bypassing
        from .audit import audit_denials
        from .signals import _gate_backed_rows
        from .watch import gate_policy, inherited_watch, model_write

        self._for_write = True
        candidates = list(objs)
        with audit_denials(), model_write(model=self.model, using=self.db) as watched:
            policy = gate_policy(self.db) if watched else None
            lineages = policy.lineages_for(self.model) if policy is not None else ()
            if (
                update_conflicts
                and update_fields
                and policy is not None
                and policy.lineages_for(self.model, update_fields)
                and not connections[self.db].features.can_return_rows_from_bulk_insert
            ):
                from .errors import LineageValidationError

                raise LineageValidationError(
                    "lineage: conflicting bulk inserts require returned row keys"
                )
            for lineage in lineages:
                lineage.validate_written(using=self.db, instances=candidates)
            if update_conflicts and update_fields and not bypassing() and policy is not None:
                watch = inherited_watch(policy.watched, self.model)
                if watch is not None and any(
                    {field.name, field.attname} & set(update_fields) & watch.fields
                    for field in self.model._meta.concrete_fields
                ):
                    raise PermissionDenied(
                        "Conflicting bulk create cannot check both sides of a backed edge; "
                        "use checked saves or sudo."
                    )
            _gate_backed_rows(candidates, using=self.db, bypass=bypassing())
            created = super().bulk_create(
                candidates,
                batch_size,
                ignore_conflicts,
                update_conflicts,
                update_fields,
                unique_fields,
            )
            for lineage in lineages:
                lineage.validate_written(
                    [row.pk for row in created if row.pk is not None], using=self.db
                )
            return created

    def bulk_update(
        self, objs: Iterable[T], fields: Iterable[str], batch_size: int | None = None
    ) -> int:
        from .audit import audit_denials
        from .watch import model_write

        self._for_write = True
        field_names = tuple(fields)
        with (
            audit_denials(),
            model_write(model=self.model, using=self.db, names=field_names),
        ):
            return super().bulk_update(objs, field_names, batch_size=batch_size)


_TrackedManagerBase = models.Manager.from_queryset(TrackedQuerySet)


# Keep the same model parameter on Django's generated, generic manager base.
class TrackedManager[M: models.Model](_TrackedManagerBase[M]):  # pyright: ignore[reportInvalidTypeArguments]
    """Unfiltered manager whose writes to columns the policy reads are gated."""
