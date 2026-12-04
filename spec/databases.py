"""Route an entire authorization store together, never a cross-database join."""

from contextlib import contextmanager
from contextvars import ContextVar

alias = ContextVar("spec_database", default=None)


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
