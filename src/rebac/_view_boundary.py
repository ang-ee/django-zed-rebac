"""Static callback classification shared by middleware and URL checks."""

from __future__ import annotations

import inspect
from types import ModuleType
from typing import Any

from django.views import View


def drf_view_class(callback: Any) -> type[Any] | None:
    """Either advertised class can identify DRF, even if the other is absent."""
    from rest_framework.views import APIView

    for name in ("cls", "view_class"):
        cls = getattr(callback, name, None)
        if isinstance(cls, type) and issubclass(cls, APIView):
            return cls
    return None


def view_boundary(callback: Any) -> tuple[Any, bool]:
    """Return the advertised view and whether its wrapper is opaque.

    Never execute a callback to discover its identity. A closure capturing a callable,
    variadic function, partial or callable object might forward to DRF: leave
    those anonymous until an identity permission runs. Plain Django functions
    and callbacks advertising a view class retain ordinary resolver behavior.
    """
    seen: set[int] = set()
    while id(callback) not in seen:
        seen.add(id(callback))
        if isinstance(getattr(callback, "cls", None), type) or isinstance(
            getattr(callback, "view_class", None), type
        ):
            return callback, False
        wrapped = getattr(callback, "__wrapped__", None)
        if wrapped is not None:
            callback = wrapped
            continue
        if not inspect.isfunction(callback):
            return callback, True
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
            if drf_view_class(value) is not None or (
                isinstance(value, type) and issubclass(value, View)
            ):
                return value, True
        opaque = any(
            callable(value) and (not isinstance(value, type) or issubclass(value, View))
            for value in variables.nonlocals.values()
        ) or bool(callback.__code__.co_flags & (inspect.CO_VARARGS | inspect.CO_VARKEYWORDS))
        return callback, opaque
    return callback, True
