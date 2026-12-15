"""Resource / subject id-attribute resolution.

Single source of truth for *which* attribute the engine reads when
building a resource_id (signals + manager) or a subject_id (the
``to_subject_ref`` Django-User / Group branches).

Every helper accepts a model class **or** a model instance and reads only
``._meta``. Pass the instance when you hold one: ``instance._meta`` resolves
through Django's ``SimpleLazyObject`` (``request.user``) to the wrapped
model's metadata, whereas ``type(instance)`` is the wrapper class and has no
``_meta``. Class-level callers (signal ``sender``, ``queryset.model``) pass
the class.

Resolution order, narrowest to broadest:

1. Per-model ``Meta.rebac_id_attr`` — recognised by
   :class:`RebacModelBase` and re-attached onto ``cls._meta``.
2. The corresponding global setting (``REBAC_RESOURCE_ID_ATTR`` for
   resources and registered model subjects, ``REBAC_USER_ID_ATTR`` for legacy
   User/Group subjects without resource metadata).
3. ``"pk"`` — the historical default; kept so existing consumers
   behave identically without opt-in.
"""

from __future__ import annotations

from typing import Any

from django.core.exceptions import FieldDoesNotExist, ValidationError
from django.db import DEFAULT_DB_ALIAS, models
from django.db.models import Q

from .conf import app_settings

# Finite recursive lowering relies on ordinary Django storage and conversion
# semantics. A custom subclass may prepare the same apparent integer differently.
_NATIVE_INTEGER_FIELDS: tuple[type[models.Field[Any, Any]], ...] = (
    models.AutoField,
    models.BigAutoField,
    models.SmallAutoField,
    models.IntegerField,
    models.BigIntegerField,
    models.SmallIntegerField,
    models.PositiveIntegerField,
    models.PositiveBigIntegerField,
    models.PositiveSmallIntegerField,
)


def type_with_prefix(rebac_type: str) -> str:
    """Return the configured wire type for an unprefixed declaration."""

    prefix = str(app_settings.REBAC_TYPE_PREFIX or "")
    return f"{prefix}{rebac_type}" if prefix else rebac_type


def resource_id_attr(model_or_instance: Any) -> str:
    """Return the attribute name used to source a resource's id.

    Accepts a model class or instance; see the module docstring.
    """
    attr = getattr(model_or_instance._meta, "rebac_id_attr", None)
    return str(attr or app_settings.REBAC_RESOURCE_ID_ATTR)


def subject_id_attr(model_or_instance: Any) -> str:
    """Return the attribute name used to source a subject's id.

    Accepts a model class or instance; see the module docstring.
    A model declaring ``Meta.rebac_resource_type`` has one object identity, so
    it follows :func:`resource_id_attr`, including its resource-setting
    fallback. Legacy User/Group models without resource metadata retain the
    actor-side ``REBAC_USER_ID_ATTR`` fallback.
    """
    attr = getattr(model_or_instance._meta, "rebac_id_attr", None)
    if attr:
        return str(attr)
    if getattr(model_or_instance._meta, "rebac_resource_type", None):
        return resource_id_attr(model_or_instance)
    return str(app_settings.REBAC_USER_ID_ATTR)


def subject_relation(model_or_instance: Any) -> str:
    """Return the optional subject-set relation declared by a Django model.

    Accepts a model class or instance; see the module docstring.
    """

    relation = getattr(model_or_instance._meta, "rebac_subject_relation", "")
    return str(relation or "")


def resource_id_field_names(model: type[models.Model], attr: str) -> set[str]:
    """The names under which a queryset's ``only()`` keeps a resource id loaded.

    ``attr`` is the model's id attribute (:func:`resource_id_attr`): ``"pk"``
    gives the primary key's name and column attribute, a field's name or
    column attribute gives both, and a name that is no field of the model (a
    property) is returned alone.
    """
    if attr == "pk":
        pk = model._meta.pk
        if pk is None:
            return set()
        return {pk.name, pk.attname}
    names = {attr}
    try:
        field = model._meta.get_field(attr)
    except FieldDoesNotExist:
        return names
    names.add(field.name)
    names.add(getattr(field, "attname", field.name))
    return names


def model_identity_fields(
    model: type[models.Model],
    attr: str,
    *,
    links: list[models.ForeignKey[Any, Any]] | None = None,
) -> tuple[models.Field[Any, Any], models.Field[Any, Any]]:
    """Return the query field and scalar conversion owner for an identity.

    Django exposes an MTI child primary key as its parent-link ``OneToOneField``.
    Relation attnames likewise address the stored scalar, while relation names
    materialize model instances and cannot be wire identities.
    When supplied, ``links`` collects each relation on the way to the scalar.
    """

    field = model._meta.pk if attr == "pk" else model._meta.get_field(attr)
    if not isinstance(field, models.Field) or isinstance(field, models.CompositePrimaryKey):
        raise ValueError(f"{model.__name__} identity {attr!r} must be a scalar field")
    scalar_field = field
    if field.is_relation:
        if not isinstance(field, (models.ForeignKey, models.OneToOneField)) or (
            attr != "pk" and attr != field.attname
        ):
            raise ValueError(f"{model.__name__} identity {attr!r} must be a scalar field")
    seen: set[int] = set()
    while scalar_field.is_relation:
        if id(scalar_field) in seen or not isinstance(
            scalar_field, (models.ForeignKey, models.OneToOneField)
        ):
            raise ValueError(f"{model.__name__} identity {attr!r} must be a scalar field")
        seen.add(id(scalar_field))
        if links is not None:
            links.append(scalar_field)
        scalar_field = scalar_field.target_field
    if isinstance(scalar_field, models.CompositePrimaryKey):
        raise ValueError(f"{model.__name__} identity {attr!r} must be a scalar field")
    return field, scalar_field


def integer_primary_key(model: type[models.Model], attr: str) -> models.Field[Any, Any] | None:
    """Return the model's own key field if its identity is a stock integer primary
    key, directly or through primary-key parent links. Otherwise return ``None``.
    """
    links: list[models.ForeignKey[Any, Any]] = []
    try:
        field, scalar = model_identity_fields(model, attr, links=links)
    except FieldDoesNotExist, ValueError:
        return None
    if (
        field is not model._meta.pk
        or type(scalar) not in _NATIVE_INTEGER_FIELDS
        or not scalar.primary_key
    ):
        return None
    for link in links:
        if not (
            isinstance(link, models.OneToOneField)
            and link.primary_key
            and link is link.model._meta.pk
            and link.remote_field.parent_link
        ):
            return None
    return field


def model_identity_filter(
    model: type[models.Model], attr: str, wire_id: str, *, using: str = DEFAULT_DB_ALIAS
) -> Q:
    """Convert a wire identity once; malformed scalar values select no row."""
    from .codec import identity_codec

    if not identity_codec(model, attr).is_canonical(wire_id, using=using):
        return Q(pk__in=[])
    _field, scalar = model_identity_fields(model, attr)
    try:
        value = scalar.to_python(wire_id)
        scalar.get_prep_value(value)
    except ValidationError, ValueError, TypeError:
        return Q(pk__in=[])
    return Q(**{attr: value})


__all__ = ["resource_id_attr", "subject_id_attr", "subject_relation", "type_with_prefix"]
