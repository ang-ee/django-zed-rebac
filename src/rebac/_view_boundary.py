"""Static callback classification shared by middleware and URL checks."""

from __future__ import annotations

import inspect
from collections.abc import Iterator
from functools import partial
from importlib.util import find_spec
from types import FunctionType, MemberDescriptorType, MethodType, ModuleType
from typing import Any, cast
from weakref import ReferenceType, ref

# Identity keys avoid invoking a consumer callable's __hash__ or __eq__. The
# target must be weak too: for as_view() it is often the key itself.
_weak_boundaries: dict[int, tuple[ReferenceType[Any], ReferenceType[Any] | None]] = {}
_strong_boundaries: dict[int, tuple[Any, Any]] = {}


def _attribute(value: Any, name: str) -> Any:
    """Read advertised metadata without running consumer descriptors."""
    try:
        attribute = inspect.getattr_static(value, name, None)
        if type(attribute) is MemberDescriptorType:
            # Native slots are stored metadata, not consumer property getters.
            return attribute.__get__(value, type(value))
        return attribute
    except Exception:
        # Introspection is best effort, including for extension/proxy objects.
        return None


def drf_view_class(callback: Any) -> type[Any] | None:
    """Either advertised class can identify DRF, even if the other is absent."""
    from rest_framework.views import APIView

    # isinstance()/inspect.isfunction() can invoke a consumer's __class__
    # descriptor. Classification needs the actual type, never a proxy's claim.
    if issubclass(type(callback), type) and issubclass(callback, APIView):
        return cast(type[Any], callback)
    for name in ("cls", "view_class"):
        cls = _attribute(callback, name)
        if issubclass(type(cls), type) and issubclass(cls, APIView):
            return cast(type[Any], cls)
    return None


def _metadata(callback: Any) -> Iterator[Any]:
    """Follow explicit wrappers, never the bodies of referenced helpers."""
    pending = [callback]
    seen: set[int] = set()
    while pending:
        value = pending.pop()
        if id(value) in seen:
            continue
        seen.add(id(value))
        yield value
        wrapped = _attribute(value, "__wrapped__")
        if wrapped is not None:
            pending.append(wrapped)
        value_type = type(value)
        if value_type is MethodType:
            pending.append(value.__func__)
        elif issubclass(value_type, partial):
            pending.append(partial.func.__get__(value, value_type))
        elif value_type is not FunctionType and not issubclass(value_type, type):
            # A callable instance's own Python implementation is its view body.
            implementation = _attribute(type(value), "__call__")
            if type(implementation) is FunctionType:
                pending.append(implementation)


def _direct_references(callback: Any) -> Iterator[Any]:
    if type(callback) is not FunctionType:
        return
    names = callback.__code__.co_names
    values = [callback.__globals__.get(name) for name in names]
    for cell in callback.__closure__ or ():
        try:
            values.append(cell.cell_contents)
        except ValueError:
            # Optional-import decorators can leave a cell empty. Keep inspecting
            # the other direct references, which may still identify a DRF view.
            continue
    for value in values:
        if callable(value):
            yield value
        elif issubclass(type(value), ModuleType):
            # Only names in this function, without invoking module __getattr__.
            for name in names:
                candidate = _attribute(value, name)
                if callable(candidate):
                    yield candidate


def _find_boundary(callback: Any) -> Any | None:
    if find_spec("rest_framework") is None:
        return None
    for view in _metadata(callback):
        if drf_view_class(view) is not None:
            return view
        for reference in _direct_references(view):
            for target in _metadata(reference):
                if drf_view_class(target) is not None:
                    return target
    return None


def view_boundary(callback: Any) -> Any | None:
    """Classify a callback once, shared by startup checks and requests.

    Only metadata and the view's direct references identify DRF. Arbitrary
    object attributes, containers and helper bodies are deliberately invisible.
    Replace the callback when changing its boundary metadata.
    """
    key = id(callback)
    cached = _weak_boundaries.get(key)
    if cached is not None and cached[0]() is callback:
        target_ref = cached[1]
        if target_ref is None:
            return None
        target = target_ref()
        if target is not None:
            return target
        # A dynamically replaced target was collected; inspect the live graph.
    strong = _strong_boundaries.get(key)
    if strong is not None and strong[0] is callback:
        return strong[1]

    target = _find_boundary(callback)
    try:
        callback_ref = ref(callback, lambda _: _weak_boundaries.pop(key, None))
        target_ref = ref(target) if target is not None else None
    except TypeError:
        # Slots-only and some extension callables require strong retention.
        _strong_boundaries[key] = (callback, target)
    else:
        _weak_boundaries[key] = (callback_ref, target_ref)
    return target
