"""Resource registry: `@rebac_resource` decorator and `to_object_ref` resolver."""

from __future__ import annotations

import builtins
from collections.abc import Callable
from typing import Any, cast

from django.apps import apps

from ._id import resource_id_attr, subject_id_attr, type_with_prefix
from .conf import app_settings
from .errors import PermissionDepthExceeded
from .types import CheckResult, ObjectRef, SubjectRef


def user_subject_type() -> str:
    """Return the installed user's canonical subject namespace without fetching a row."""

    from django.contrib.auth import get_user_model

    return model_resource_type(get_user_model()) or type_with_prefix(app_settings.REBAC_USER_TYPE)


def _resolve_dotted(obj: Any, attr_path: str) -> Any:
    """Resolve a dotted attribute path against ``obj``.

    ``"a.b.c"`` → ``obj.a.b.c``. Used by ``to_object_ref`` to support
    ``rebac_id_attr = "_view_meta.source.operation"`` on view classes
    registered via ``RebacObjectMeta``.
    """
    value = obj
    for part in attr_path.split("."):
        value = getattr(value, part)
    return value


def model_resource_type(model_or_instance: Any) -> str | None:
    """Return the wire resource type from a model class or instance's metadata.

    Instances resolve through lazy wrappers (see ``rebac._id``); classes are
    read directly. Returns ``None`` for anything without REBAC metadata.
    """
    meta = getattr(model_or_instance, "_meta", None)
    if meta is None:
        return None
    rebac_type = getattr(meta, "rebac_resource_type", None)
    if not rebac_type:
        return None
    return type_with_prefix(str(rebac_type))


def model_read_action(model_or_instance: Any) -> str:
    """The action a model's rows are read with: ``Meta.rebac_default_action``, else ``read``."""
    return str(getattr(model_or_instance._meta, "rebac_default_action", "read"))


# Django replaces the cached model list on apps.clear_cache(). Keep the list
# itself for the identity check and publish only a complete index.
_resource_models: tuple[list[type[Any]], str | None, dict[str, type[Any]]] | None = None


def model_for_resource_type(resource_type: str) -> Any | None:
    """Return the first Django model declaring the wire type, if one exists."""
    global _resource_models
    models = apps.get_models()
    prefix = app_settings.REBAC_TYPE_PREFIX
    current = _resource_models
    if current is None or current[0] is not models or current[1] != prefix:
        index: dict[str, type[Any]] = {}
        for model in models:
            if (wire_type := model_resource_type(model)) is not None:
                index.setdefault(wire_type, model)
        current = _resource_models = models, prefix, index
    return current[2].get(resource_type)


def stores_rows(model: Any) -> bool:
    """Whether the library may read the model's table without being asked to.

    Django manages the table of a managed model, so it exists. An unmanaged
    model may be the anchor of a resource type whose objects exist only in
    relationships, and have no table.
    """
    concrete = model._meta.concrete_model
    return concrete is not None and bool(concrete._meta.managed)


def model_for_subject_type(subject_type: str) -> tuple[Any, str] | None:
    """Return ``(model, id_attr)`` for a subject type that maps onto a Django model.

    Inverse of :func:`rebac.actors.to_subject_ref` for model-backed subjects,
    with the same precedence: a loaded model declaring ``subject_type`` as its
    ``Meta.rebac_resource_type`` wins (its object identity is its subject
    identity); the configured ``REBAC_USER_TYPE`` / ``REBAC_GROUP_TYPE`` then
    map onto Django's user model and contrib ``Group`` with the actor-side id
    attribute; then Django models registered with ``@rebac_subject`` and their
    declared identity attribute. ``None`` when nothing maps.
    """
    model = model_for_resource_type(subject_type)
    if model is not None:
        return model, resource_id_attr(model)
    if subject_type == type_with_prefix(app_settings.REBAC_USER_TYPE):
        from django.contrib.auth import get_user_model

        user_model = get_user_model()
        return user_model, subject_id_attr(user_model)
    if subject_type == type_with_prefix(app_settings.REBAC_GROUP_TYPE):
        from django.contrib.auth.models import Group

        return Group, subject_id_attr(Group)
    from django.db import models

    from .actors import _subject_registry

    for cls, (type_, attr) in _subject_registry.items():
        if type_with_prefix(type_) == subject_type and issubclass(cls, models.Model):
            return cls, attr
    return None


def model_resource_id(obj: Any) -> str:
    """Resolve a model instance's configured REBAC id attribute."""
    attr = resource_id_attr(obj)
    try:
        value = _resolve_dotted(obj, attr)
    except AttributeError as exc:
        raise TypeError(
            f"Cannot resolve {obj.__class__.__name__} to ObjectRef: "
            f"rebac_id_attr={attr!r} not found on instance ({exc})."
        ) from exc
    if value is None or (isinstance(value, str) and not value):
        raise TypeError(
            f"Cannot resolve {obj.__class__.__name__} to ObjectRef: "
            f"rebac_id_attr={attr!r} resolved to an empty value."
        )
    return str(value)


_resource_registry: dict[type, tuple[str, str]] = {}
"""Mapping `cls -> (rebac_type, id_attr)` populated by `@rebac_resource`."""


def rebac_resource(*, type: str, id_attr: str = "pk") -> Callable[[type], type]:
    """Register a class as a known REBAC resource type.

    Lets `to_object_ref(instance)` work without a `Meta.rebac_resource_type`
    binding — useful for plain Python entities (S3 prefixes, queue names,
    anything stable-id'd).
    """
    rebac_type = type
    rebac_id_attr = id_attr

    def _decorator(cls: builtins.type) -> builtins.type:
        _resource_registry[cls] = (rebac_type, rebac_id_attr)
        return cls

    return _decorator


def row_alias(obj: Any, action: str | None = None) -> str | None:
    """The database a stored row is asked about.

    A question about reading it (the model's read action, a ``read__<field>``
    gate) is about the values in hand, and is asked where they were read. Any
    other question is about what a write may do, and is asked where the row's
    writes go: its own database, unless a router sends its model's writes
    elsewhere (a replica's row is then asked about on the primary). ``action``
    of ``None`` asks for the write side.

    An object no read or save produced, and one that is no model instance, has
    no database: the question goes where the backend routes a point check.
    """
    from django.db import models, router

    if not isinstance(obj, models.Model) or obj._state.db is None:
        return None
    # Through the instance: a lazy wrapper (``request.user``) is a model
    # instance to ``isinstance`` and its own class to ``type``.
    meta = obj._meta
    if action is not None and (
        action.startswith("read__") or action == model_read_action(obj) or action == "read"
    ):
        return obj._state.db
    return router.db_for_write(meta.model, instance=obj)


def check_row(
    active: Any,
    obj: Any,
    *,
    subject: SubjectRef,
    action: str,
    resource: ObjectRef,
    **options: Any,
) -> CheckResult:
    """A point check of ``active`` (the caller's backend) about ``obj``, on the row's database.

    ``resource`` is the object's reference and ``options`` the check's other
    arguments (``context``, ``consistency``), passed as the caller gave them.
    An object with no database of its own, and a backend that names none, are
    asked the public question.
    """
    alias = row_alias(obj, action)
    decide_on = getattr(active, "_check_on", None)
    question: dict[str, Any] = {
        "subject": subject,
        "action": action,
        "resource": resource,
        **options,
    }
    if alias is None or decide_on is None:
        return cast(CheckResult, active.check_access(**question))
    return cast(CheckResult, decide_on(alias, **question))


def has_row(
    active: Any, obj: Any, *, subject: SubjectRef, action: str, resource: ObjectRef
) -> bool:
    """A Boolean row gate; an undecidable depth/residual budget denies."""
    alias = row_alias(obj, action)
    decide_on = getattr(active, "_has_on", None)
    try:
        if alias is None or decide_on is None:
            return bool(active.has_access(subject=subject, action=action, resource=resource))
        return bool(decide_on(alias, subject=subject, action=action, resource=resource))
    except PermissionDepthExceeded:
        return False


def to_object_ref(obj: Any) -> ObjectRef:
    """Resolve ``obj`` to an :class:`ObjectRef`.

    Lookup precedence (mutually exclusive — a class should declare exactly one):

    1. **Django model** via ``RebacMixin`` — reads
       ``obj._meta.rebac_resource_type``.
    2. **`@rebac_resource` registry** — class explicitly registered.
    3. **`RebacObjectMeta` class** — non-model resources (views, menus) with
       class-level ``_rebac_resource_type`` captured from a ``Meta`` inner
       class by the :class:`~rebac.mixins.RebacObjectMeta` metaclass.

    All paths apply :data:`app_settings.REBAC_TYPE_PREFIX` so the wire form
    is consistent regardless of how the resource was declared.

    Raises :class:`TypeError` if no path resolves ``obj``.
    """
    # 1. Django model with RebacMixin
    rebac_type = model_resource_type(obj)
    if rebac_type:
        return ObjectRef(rebac_type, model_resource_id(obj))

    # 2. @rebac_resource registry
    for cls, (type_, id_attr) in _resource_registry.items():
        if isinstance(obj, cls):
            try:
                value = _resolve_dotted(obj, id_attr)
            except AttributeError as exc:
                raise TypeError(
                    f"Cannot resolve {obj.__class__.__name__} to ObjectRef: "
                    f"rebac_id_attr={id_attr!r} not found on instance ({exc})."
                ) from exc
            if value is None or value == "":
                raise TypeError(f"Cannot resolve {obj.__class__.__name__} to ObjectRef: empty ID.")
            return ObjectRef(type_with_prefix(type_), str(value))

    # 3. RebacObjectMeta — class-level _rebac_resource_type (views, menus, etc.)
    cls_obj = type(obj)
    resource_type = getattr(cls_obj, "_rebac_resource_type", None)
    if resource_type:
        id_attr = getattr(cls_obj, "_rebac_id_attr", "pk")
        try:
            resource_id = _resolve_dotted(obj, id_attr)
        except AttributeError as exc:
            raise TypeError(
                f"Cannot resolve {cls_obj.__name__} to ObjectRef: "
                f"rebac_id_attr={id_attr!r} not found on instance ({exc})."
            ) from exc
        if resource_id is None or resource_id == "":
            raise TypeError(f"Cannot resolve {cls_obj.__name__} to ObjectRef: empty ID.")
        return ObjectRef(type_with_prefix(resource_type), str(resource_id))

    raise TypeError(
        f"Cannot resolve {obj.__class__.__name__} to ObjectRef. "
        f"Add Meta.rebac_resource_type, decorate with @rebac_resource, "
        f"or pass an ObjectRef directly."
    )
