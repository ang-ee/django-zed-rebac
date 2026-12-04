"""DRF integration: RebacPermission + RebacFilterBackend.

Requires ``djangorestframework`` (the ``[drf]`` extra). This module is
loaded by AppConfig.ready when DRF is installed. Every supported DRF callback
then owns its authentication and response-rendering scope.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from functools import wraps
from typing import Any, cast

from django.core.exceptions import ImproperlyConfigured
from rest_framework.filters import BaseFilterBackend
from rest_framework.permissions import BasePermission

from .actors import (
    _current_actor,
    _sudo_state,
    anonymous_actor,
    current_actor,
    enforcing,
    get_actor_resolver,
    sudo,
)
from .backends import backend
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
    actor_token = _current_actor.set(anonymous_actor())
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
    """Optional compatibility base; DRF authentication scoping is automatic."""


_original_dispatch: Any = None
_original_authentication: Any = None
_original_initial: Any = None
_factories: set[Any] = set()


def _view_problem(cls: Any, actions: Any = ()) -> str | None:
    """Identify boundaries whose authentication lifetime we cannot own."""
    from rest_framework.views import APIView

    if not isinstance(cls, type) or not issubclass(cls, APIView):
        return None
    view: Any = cls
    for name in ("dispatch", *view.http_method_names, *actions):
        handler = getattr(cls, name, None)
        # @api_view wraps the original function in a synchronous closure.
        enclosed = [cell.cell_contents for cell in (getattr(handler, "__closure__", None) or ())]
        if inspect.iscoroutinefunction(handler) or any(
            inspect.iscoroutinefunction(f) for f in enclosed
        ):
            return "asynchronous DRF views are unsupported"
    if (
        view.dispatch is not _dispatch
        or view.perform_authentication is not _authenticate
        or view.initial is not _original_initial
        or getattr(view.as_view, "__func__", None) not in _factories
    ):
        return "custom DRF as_view/dispatch/initial/perform_authentication boundary is unsupported"
    return None


def _validate_view(cls: Any, actions: Any = ()) -> None:
    problem = _view_problem(cls, actions)
    if problem:
        raise ImproperlyConfigured(f"rebac.E029: {cls.__name__}: {problem}.")


def _capture_response(response: Any) -> Any:
    if getattr(response, "streaming", False):
        raise ImproperlyConfigured("REBAC does not support streaming DRF responses.")
    render = getattr(response, "render", None)
    if callable(render):
        actor, bypass = current_actor(), _sudo_state.get()

        @wraps(render)
        def scoped_render(*args: Any, **kwargs: Any) -> Any:
            actor_token = _current_actor.set(actor)
            sudo_token = _sudo_state.set(bypass)
            try:
                return render(*args, **kwargs)
            finally:
                _sudo_state.reset(sudo_token)
                _current_actor.reset(actor_token)

        response.render = scoped_render
    return response


def _run_view(callback: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    if _view_scope.get() is not None:
        return callback(*args, **kwargs)
    with _view_actor_scope():
        return _capture_response(callback(*args, **kwargs))


def _dispatch(self: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
    _validate_view(type(self), getattr(self, "action_map", {}).values())
    return _run_view(_original_dispatch, self, request, *args, **kwargs)


def _authenticate(self: Any, request: Any) -> None:
    _original_authentication(self, request)
    _subject_from_request(request)


def _install_actor_boundary() -> None:
    """Install once at app-ready; no database or backend access."""
    global _original_dispatch, _original_authentication, _original_initial
    from rest_framework.views import APIView
    from rest_framework.viewsets import ViewSetMixin

    if _original_dispatch is not None:
        return
    _original_dispatch = APIView.dispatch
    _original_authentication = APIView.perform_authentication
    _original_initial = APIView.initial
    APIView.dispatch = _dispatch
    APIView.perform_authentication = _authenticate

    def factory(original: Any) -> Any:
        @wraps(original)
        def as_view(cls: Any, *args: Any, **kwargs: Any) -> Any:
            callback = original(cls, *args, **kwargs)

            @wraps(callback)
            def view(*args: Any, **kwargs: Any) -> Any:
                # Validate at request time too, even when checks were not run.
                with _view_actor_scope():
                    _validate_view(cls, getattr(callback, "actions", {}).values())
                    return _capture_response(callback(*args, **kwargs))

            return view

        _factories.add(as_view)
        return classmethod(as_view)

    APIView.as_view = factory(APIView.as_view.__func__)
    ViewSetMixin.as_view = factory(ViewSetMixin.as_view.__func__)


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
        return queryset.with_actor(subject)


def _subject_from_request(request: Any) -> SubjectRef:
    scope = _view_scope.get()
    if scope is not None and scope.request is request:
        return cast(SubjectRef, current_actor())
    subject = get_actor_resolver()(request)
    if inspect.isawaitable(subject):
        if inspect.iscoroutine(subject):
            subject.close()
        raise ImproperlyConfigured("Synchronous DRF views require a synchronous actor resolver.")
    subject = subject if subject is not None else anonymous_actor()
    if scope is not None:
        _current_actor.set(subject)
        _sudo_state.set(None)
        scope.request = request
        from .middleware import ActorMiddleware

        if ActorMiddleware._should_sudo(request, subject):
            scope.enter_context(sudo(reason="superuser-bypass"))
    return subject
