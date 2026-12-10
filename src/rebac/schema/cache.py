"""Schema snapshots pinned to evaluator and operation scopes."""

from __future__ import annotations

from collections.abc import Callable
from contextvars import ContextVar
from datetime import datetime
from functools import wraps
from typing import Any, NamedTuple
from weakref import WeakKeyDictionary

from django.db.backends.base.base import BaseDatabaseWrapper

from .ast import Schema


class SchemaSnapshot(NamedTuple):
    schema: Schema
    expires_at: datetime | None
    generation: int
    invalidation_generation: int
    revision: str | None = None
    using: str | None = None
    baseline: Schema | None = None
    overrides: tuple[Any, ...] = ()


class SchemaScope:
    """Pin policy snapshots until an evaluator or operation scope exits."""

    def __init__(self) -> None:
        self.connections: WeakKeyDictionary[
            BaseDatabaseWrapper, WeakKeyDictionary[Any, SchemaSnapshot]
        ] = WeakKeyDictionary()
        self.users = 0

    def snapshots(self, connection: BaseDatabaseWrapper) -> WeakKeyDictionary[Any, SchemaSnapshot]:
        pins = self.connections.get(connection)
        if pins is None:
            pins = WeakKeyDictionary()
            self.connections[connection] = pins
        return pins

    def clear(self) -> None:
        self.connections.clear()


operation_scope: ContextVar[SchemaScope | None] = ContextVar("rebac_schema_operation", default=None)


def schema_operation[**P, R](method: Callable[P, R]) -> Callable[P, R]:
    """Pin one validated schema during an operation, including nested checks."""

    @wraps(method)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
        token = None
        if operation_scope.get() is None:
            token = operation_scope.set(SchemaScope())
        try:
            return method(*args, **kwargs)
        finally:
            if token is not None:
                scope = operation_scope.get()
                if scope is not None:
                    scope.clear()
                operation_scope.reset(token)

    return wrapped


def schema_compilation[**P](factory: Callable[P, Any]) -> Callable[P, Any]:
    """Include compiler creation and rendering in the same schema operation.

    Django separates ``get_compiler()`` from ``as_sql()``. A bare compiler
    owns its preparation pin until its first render, not an ambient context
    between the calls. An enclosing operation always wins. No pin survives
    a render (even a failed one), and later renders start fresh operations.
    The compiler's class-level render owner consumes the pending state; never
    bind an instance method here, which would shadow later compiler mixins.
    """

    @wraps(factory)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> Any:
        pending = SchemaScope() if operation_scope.get() is None else None
        token = operation_scope.set(pending) if pending is not None else None
        try:
            compiler = factory(*args, **kwargs)
        except BaseException:
            if pending is not None:
                pending.clear()
            raise
        finally:
            if token is not None:
                operation_scope.reset(token)

        compiler._rebac_schema_pending = pending
        return compiler

    return wrapped
