"""Static callback classification shared by middleware and URL checks."""

from __future__ import annotations

import inspect
from functools import partial
from types import ModuleType
from typing import Any


def drf_view_class(callback: Any) -> type[Any] | None:
    """Either advertised class can identify DRF, even if the other is absent."""
    from rest_framework.views import APIView

    if isinstance(callback, type) and issubclass(callback, APIView):
        return callback
    for name in ("cls", "view_class"):
        cls = getattr(callback, name, None)
        if isinstance(cls, type) and issubclass(cls, APIView):
            return cls
    return None


def view_boundary(callback: Any) -> Any | None:
    """Find an identifiable DRF target without executing consumer code.

    Callable shape alone says nothing about authentication. Follow wrapper
    metadata, methods, partials and directly referenced callbacks/classes.
    Dispatch through arbitrary object attributes or containers is not visible;
    those applications must expose their DRF target with wrapper metadata.
    """
    seen: set[int] = set()

    def visit(callback: Any) -> Any | None:
        if id(callback) in seen:
            return None
        seen.add(id(callback))
        if drf_view_class(callback) is not None:
            return callback
        wrapped = getattr(callback, "__wrapped__", None)
        if wrapped is not None:
            return visit(wrapped)
        if inspect.ismethod(callback):
            return visit(callback.__func__)
        if isinstance(callback, partial):
            return visit(callback.func)
        if not inspect.isfunction(callback):
            if callable(callback) and not isinstance(callback, type):
                return visit(type(callback).__call__)
            return None
        # A forwarding function may name its target globally or through an
        # imported module. Read only attributes named by its code, without
        # invoking module __getattr__ or executing a callback.
        variables = inspect.getclosurevars(callback)
        values = [*variables.globals.values(), *variables.nonlocals.values()]
        candidates = [
            vars(value).get(name)
            for value in values
            if isinstance(value, ModuleType)
            for name in callback.__code__.co_names
        ]
        for value in [*values, *candidates]:
            if callable(value):
                target = visit(value)
                if target is not None:
                    return target
        return None

    return visit(callback)
