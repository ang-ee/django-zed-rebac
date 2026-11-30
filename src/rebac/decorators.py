"""Public decorators."""

from __future__ import annotations

from collections.abc import Callable
from functools import wraps
from inspect import signature
from typing import Any

from .actors import current_actor, enforcing, is_sudo
from .errors import NoActorResolvedError, PermissionDenied
from .resources import check_row, to_object_ref
from .resources import rebac_resource as _rebac_resource_register
from .types import CheckResult, ObjectRef, SubjectRef

rebac_resource = _rebac_resource_register


def check_permission(
    action: str,
    resource: Any,
    *,
    actor: Any = None,
    context: dict[str, Any] | None = None,
) -> CheckResult:
    """Check ``action`` on ``resource`` as the effective actor.

    The function form of :func:`require_permission`: an explicit ``actor``
    is asked first, then ambient sudo answers ``HAS``, then the current
    actor is asked.  With none of them, :class:`NoActorResolvedError`.
    ``resource`` is an :class:`ObjectRef` or a model instance; for an
    instance that carries an actor (``with_actor``, ``sudo``) and no explicit
    ``actor``, the instance's effective actor answers, as for its own
    ``check_access``.  ``resource`` names a stored row: to ask whether an
    unsaved instance may be created, use ``instance.check_access("create")``.
    """
    from . import backend
    from .actors import to_subject_ref
    from .mixins import RebacMixin

    subject: SubjectRef | None
    if not enforcing():
        return CheckResult.has(reason="permissions are not enforced")
    if actor is None and isinstance(resource, RebacMixin):
        subject, unscoped = resource.effective_actor(strict=False)
        if unscoped:
            return CheckResult.has(reason="sudo")
    elif actor is None and is_sudo():
        return CheckResult.has(reason="sudo")
    else:
        subject = to_subject_ref(actor) if actor is not None else current_actor()
    if subject is None:
        raise NoActorResolvedError(f"check_permission({action!r}) called with no actor in scope")
    if isinstance(resource, ObjectRef):
        return backend().check_access(
            subject=subject, action=action, resource=resource, context=context
        )
    # A row is asked about on its own database, as its own check_access() is.
    return check_row(
        backend(),
        resource,
        subject=subject,
        action=action,
        resource=to_object_ref(resource),
        context=context,
    )


def require_permission(
    action: str,
    *,
    resource_type: str | None = None,
    resource_id: str | None = None,
    resource_arg: str | None = None,
    actor_arg: str | None = None,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Gate a callable on a REBAC permission.

    Usage:
        @require_permission("invoke",
            resource_type="celery/task/reindex",
            resource_id="*")
        @shared_task
        def reindex(): ...

    Or, for callables that receive an instance:
        @require_permission("write", resource_arg="post")
        def edit(post): ...

    The actor resolves from `current_actor()` unless `actor_arg` names a
    declared callable parameter. Named actor and resource parameters may be
    passed positionally or by keyword. An explicit actor always takes
    precedence over ambient sudo.
    """

    def _decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        fn_signature = signature(fn)
        for option, parameter in (("actor_arg", actor_arg), ("resource_arg", resource_arg)):
            if parameter is not None and parameter not in fn_signature.parameters:
                raise ValueError(
                    f"@require_permission {option}={parameter!r} is not a parameter of "
                    f"{fn.__qualname__}"
                )

        @wraps(fn)
        def _wrapped(*args: Any, **kwargs: Any) -> Any:
            if not enforcing():
                # REBAC_ENABLED = False: nothing is checked, with an actor or without.
                return fn(*args, **kwargs)
            bound = fn_signature.bind(*args, **kwargs)
            bound.apply_defaults()

            # Resolve actor.
            actor_ref: SubjectRef | None
            if actor_arg is not None:
                from .actors import to_subject_ref

                actor = bound.arguments[actor_arg]
                if actor is None:
                    raise NoActorResolvedError(
                        f"@require_permission({action!r}) actor_arg {actor_arg!r} resolved to None"
                    )
                actor_ref = to_subject_ref(actor)
            else:
                if is_sudo():
                    return fn(*args, **kwargs)
                actor_ref = current_actor()
            if actor_ref is None:
                raise NoActorResolvedError(
                    f"@require_permission({action!r}) called with no actor in scope"
                )

            # Resolve resource.
            asked: Any
            if resource_arg is not None:
                obj = bound.arguments[resource_arg]
                if obj is None:
                    raise ValueError(f"resource_arg {resource_arg!r} produced no value")
                resource = to_object_ref(obj)
                # The object itself: a stored row is asked about on its own database.
                asked = obj
            elif resource_type is not None:
                resource = asked = ObjectRef(resource_type, resource_id or "")
            else:
                raise ValueError(
                    "@require_permission requires either resource_type=... or resource_arg=..."
                )

            result = check_permission(action, asked, actor=actor_ref)
            if not result.allowed:
                raise PermissionDenied(f"Denied: {actor_ref} cannot {action} {resource}")
            return fn(*args, **kwargs)

        return _wrapped

    return _decorator
