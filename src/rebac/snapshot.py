"""One transaction for a unit of reading, in which decisions are kept (proposal 0020).

Facts read early in a request (a parent admitted, an actor's grant profile, a
constant arm decided) are used by statements that run later in it. By default,
the library keeps no decision inside a transaction, because a rollback could
leave it stale. ``read_snapshot()`` is the transaction of which the library knows that
cannot happen: nothing it has decided inside can be rolled back, since a
relationship write through the library ends the snapshot's standing.
Opt-in evaluator scope reuse instead uses the connection's transaction state
and write invalidation in ``LocalBackend._cache_generation``; it does not grant
or depend on this snapshot's standing.

How consistent the reads are with each other under other transactions' commits
is the transaction's isolation level, which the application chooses: Django's
``OPTIONS["isolation_level"]`` for the connection, or its own transaction
entered before this one. ``isolated()`` reports what the connection is
configured for. The library issues no database-specific SQL, so it neither
sets nor reads a level per transaction.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from types import MappingProxyType

from django.db import connections, transaction

from .errors import RebacError

# A nested use of the same alias shares its outer snapshot's identity.
_aliases: ContextVar[Mapping[str, object]] = ContextVar(
    "rebac_read_snapshot", default=MappingProxyType({})
)


class SnapshotUnavailable(RebacError):
    """The open transaction already holds relationship writes that may roll back."""


def covers(alias: str) -> bool:
    """Whether reads on ``alias`` are inside a read snapshot."""
    return alias in _aliases.get()


def _identity(alias: str) -> object | None:
    """An observation made before this isolated snapshot cannot serve it."""
    return _aliases.get()[alias] if covers(alias) and isolated(alias) else None


def broken(alias: str) -> None:
    """A library write on ``alias``: what is decided from here on may be rolled back."""
    current = _aliases.get()
    if alias in current:
        _aliases.set({name: token for name, token in current.items() if name != alias})


def isolated(alias: str) -> bool:
    """Whether the connection's transactions each read one snapshot of the data.

    SQLite's always do. PostgreSQL's do when the connection is configured for
    repeatable read or serializable (``OPTIONS["isolation_level"]``); a level
    the application sets by its own statement is not visible here.
    """
    connection = connections[alias]
    if connection.vendor == "sqlite":
        return True
    level = getattr(connection, "isolation_level", None)
    return getattr(level, "name", "") in ("REPEATABLE_READ", "SERIALIZABLE")


@contextmanager
def read_snapshot(using: str | None = None) -> Iterator[None]:
    """Run the block's reads on ``using`` in one transaction, keeping decisions inside it.

    Opens a transaction, or joins the one already open. Joining a transaction
    in which this thread has written relationship rows raises
    ``SnapshotUnavailable``: those rows may still roll back. A relationship
    write through the library inside the block ends the snapshot's standing,
    and by default the library keeps no decision after it.
    """
    from .backends import local
    from .models import active_relationship_model

    alias = using or active_relationship_model().objects.db
    if covers(alias):
        yield
        return
    if local.uncommitted_relationship_writes(alias):
        raise SnapshotUnavailable(
            f"read_snapshot() was entered on {alias!r} inside a transaction that has written "
            "relationship rows. Enter it before those writes, or after the transaction ends."
        )
    with transaction.atomic(using=alias):
        _aliases.set({**_aliases.get(), alias: object()})
        try:
            yield
        finally:
            # Do not restore a different alias broken inside this block.
            broken(alias)
