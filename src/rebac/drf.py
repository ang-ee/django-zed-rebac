"""DRF permission hooks and explicit queryset scoping.

ActorMiddleware owns the request lifetime; no DRF classes or responses are patched.
"""

from __future__ import annotations

from typing import Any

from rest_framework.filters import BaseFilterBackend
from rest_framework.permissions import BasePermission

from .actors import anonymous_actor, enforcing
from .backends import backend
from .middleware import _install_actor, _request_identity, _resolve_actor
from .resources import _resource_registry, model_resource_type, to_object_ref
from .types import ObjectRef, SubjectRef

_DEFAULT_ACTION_MAP = {
    "list": "read",
    "retrieve": "read",
    "metadata": "read",
    "create": "create",
    "update": "write",
    "partial_update": "write",
    "destroy": "delete",
    "get": "read",
    "head": "read",
    "options": "read",
    "post": "create",
    "put": "write",
    "patch": "write",
    "delete": "delete",
}


class RebacViewMixin:
    """Compatibility marker. Install RebacIdentity or RebacPermission for identity."""


class RebacIdentity(BasePermission):  # type: ignore[misc]  # untyped third-party base
    """Install the resolved DRF identity; leave admission to the application's policy."""

    def has_permission(self, request: Any, view: Any) -> bool:  # pyright: ignore[reportIncompatibleMethodOverride]
        if enforcing():
            _subject_from_request(request)
        return True


class RebacPermission(RebacIdentity):
    """Routes per-action permission through `backend().has_access`.

    Override `action_map` to customise:
        class MyPerm(RebacPermission):
            action_map = {**RebacPermission.action_map, "publish": "publish"}
    """

    action_map = _DEFAULT_ACTION_MAP

    def _action_for_view(self, request: Any, view: Any) -> str | None:
        action_name = getattr(view, "action", None) or request.method.lower()
        action_map = {**self.action_map, **getattr(view, "rebac_action_map", {})}
        action: str | None = action_map.get(action_name)
        return action

    # pyright infers BasePermission's `return True` body as `Literal[True]`;
    # widening to `bool` is the correct override, not an incompatibility.
    def has_permission(self, request: Any, view: Any) -> bool:  # pyright: ignore[reportIncompatibleMethodOverride]
        if not enforcing():
            return True
        subject = _subject_from_request(request)
        rebac_action = self._action_for_view(request, view)
        if rebac_action is None:
            return False

        # Read admission is separate from row authorization: empty lists are
        # valid, and DRF checks concrete detail objects after queryset scoping.
        if rebac_action in {"read", "create"}:
            return True

        model_cls = getattr(getattr(view, "queryset", None), "model", None)
        rebac_type = model_resource_type(model_cls) if model_cls is not None else None
        if not rebac_type:
            return True

        # Non-read collection actions require the model-level permission.
        return backend().has_access(
            subject=subject,
            action=rebac_action,
            resource=ObjectRef(rebac_type, ""),
        )

    def has_object_permission(self, request: Any, view: Any, obj: Any) -> bool:  # pyright: ignore[reportIncompatibleMethodOverride]
        if not enforcing():
            return True
        subject = _subject_from_request(request)
        rebac_action = self._action_for_view(request, view)
        if rebac_action is None:
            return False

        try:
            resource = to_object_ref(obj)
        except TypeError:
            declared = (
                model_resource_type(obj) is not None
                or bool(getattr(type(obj), "_rebac_resource_type", None))
                or any(isinstance(obj, cls) for cls in _resource_registry)
            )
            return not declared
        from .resources import has_row

        # A row is asked about on its own database, as its own check_access() is.
        return has_row(backend(), obj, subject=subject, action=rebac_action, resource=resource)


class RebacFilterBackend(BaseFilterBackend):  # type: ignore[misc]  # untyped third-party base
    """Scopes a viewset's queryset to the actor."""

    def filter_queryset(self, request: Any, queryset: Any, view: Any) -> Any:
        if not enforcing() or not hasattr(queryset, "with_actor"):
            return queryset
        identity = _request_identity.get()
        subject = identity[1] if identity is not None and identity[0] is request else None
        return queryset.with_actor(subject if subject is not None else anonymous_actor())


def _subject_from_request(request: Any) -> SubjectRef:
    identity = _request_identity.get()
    if identity is not None and identity[0] is request and identity[1] is not None:
        return identity[1]
    resolved = _resolve_actor(request)
    subject = resolved if resolved is not None else anonymous_actor()
    # Direct as_view() calls have no middleware owner to reset ambient state.
    if identity is not None:
        _install_actor(request, subject)
    return subject
