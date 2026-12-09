"""Route an entire authorization store together, never a cross-database join."""

from contextlib import contextmanager
from contextvars import ContextVar

alias = ContextVar("spec_database", default=None)


def close_worker_connections(wrappers):
    """Close a finished worker's current handle once, even across fixtures.

    SQLite memory databases ignore wrapper.close(); the DB-API close also
    works after a worker thread has exited. Forget the handle on the wrapper
    so another fixture cannot close it again (mysqlclient refuses that).
    """
    for wrapper in wrappers:
        if wrapper.connection is not None:
            wrapper.connection.close()
            wrapper.connection = None


class ScenarioRouter:
    def db_for_read(self, model, **hints):
        return alias.get()

    def db_for_write(self, model, **hints):
        return alias.get()


@contextmanager
def route_to(using):
    token = alias.set(using)
    try:
        yield
    finally:
        alias.reset(token)
