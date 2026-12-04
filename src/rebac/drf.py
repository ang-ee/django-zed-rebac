"""DRF integration: RebacPermission + RebacFilterBackend.

Requires ``djangorestframework`` (the ``[drf]`` extra). This module is
never imported by ``rebac/__init__.py`` — only consumers wiring the DRF
integration import it, and they are expected to have DRF installed. A
missing dependency therefore surfaces as a plain ``ImportError`` naming
``rest_framework`` at the point of import, which is the correct
fail-fast behaviour.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from typing import Any, cast

from django.core.exceptions import ImproperlyConfigured
from rest_framework.filters import BaseFilterBackend
from rest_framework.permissions import BasePermission
from rest_framework.request import Request

from .actors import _current_actor, _sudo_state, enforcing, is_sudo, sudo, to_subject_ref
from .backends import backend
from .errors import NoActorResolvedError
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


class _ViewScope(ExitStack):
    request: Any = None


_view_scope: ContextVar[_ViewScope | None] = ContextVar("rebac_drf_view", default=None)


@contextmanager
def _view_actor_scope() -> Iterator[None]:
    """Own every actor/sudo change made during one DRF callback."""
    actor_token = _current_actor.set(None)
    sudo_token = _sudo_state.set(None)
    try:
        with _ViewScope() as stack:
            token = _view_scope.set(stack)
            try:
                yield
            finally:
                _view_scope.reset(token)
    finally:
        _sudo_state.reset(sudo_token)
        _current_actor.reset(actor_token)


class RebacViewMixin:
    """Scope DRF authentication, permissions, view execution and serializer saves.

    Put this before APIView or a viewset base in the inheritance list.
    """

    def dispatch(self, request: Any, *args: Any, **kwargs: Any) -> Any:
        with _view_actor_scope():
            return cast(Any, super()).dispatch(request, *args, **kwargs)

    def perform_authentication(self, request: Any) -> None:
        cast(Any, super()).perform_authentication(request)
        _subject_from_request(request)


class RebacPermission(BasePermission):  # type: ignore[misc]  # untyped third-party base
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
        subject = _subject_from_request(request)
        if not enforcing():
            return True
        rebac_action = self._action_for_view(request, view)
        if rebac_action is None:
            return False

        if subject is None:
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
        subject = _subject_from_request(request)
        if not enforcing():
            return True
        rebac_action = self._action_for_view(request, view)
        if rebac_action is None:
            return False

        if subject is None:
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
        if not hasattr(queryset, "as_user"):
            return queryset
        subject = _subject_from_request(request)
        if subject is None:
            return queryset.none()
        if _view_scope.get() is not None and is_sudo():
            return queryset.sudo(reason="superuser-bypass")
        return queryset.with_actor(subject)


def _subject_from_request(request: Any) -> SubjectRef | None:
    user = getattr(request, "user", None)
    try:
        subject = to_subject_ref(user) if user is not None else None
    except NoActorResolvedError:
        subject = None
    scope = _view_scope.get()
    if isinstance(request, Request) and scope is None and enforcing():
        raise ImproperlyConfigured("DRF REBAC requires RebacViewMixin to scope the view.")
    if scope is not None and scope.request is not request:
        # No ambient session identity or sudo can survive DRF authentication.
        _current_actor.set(subject)
        _sudo_state.set(None)
        scope.request = request
        from .middleware import ActorMiddleware

        if ActorMiddleware(lambda r: None)._should_sudo(request, subject):
            scope.enter_context(sudo(reason="superuser-bypass"))
    return subject
