"""Field-level read visibility helpers for ``read__<field>`` gates."""

from __future__ import annotations

import warnings
from collections.abc import Iterable
from contextlib import nullcontext
from functools import partial
from typing import TYPE_CHECKING, Any, Literal, cast

from django.core.exceptions import FieldDoesNotExist, ImproperlyConfigured
from django.db import models, router

from ._id import resource_id_attr
from .conf import app_settings
from .resources import model_resource_type
from .schema.ast import Definition, Schema
from .schema.walker import field_gated_actions
from .types import CheckResult, FieldDenyMode, ObjectRef, PermissionResult, SubjectRef

if TYPE_CHECKING:  # pragma: no cover
    from .backends.local import LocalBackend
    from .rowscope import Origin


FIELD_DENY_MODES = frozenset({"allow", "redact", "omit", "raise"})


def validate_field_deny_mode(mode: Any) -> FieldDenyMode:
    if mode not in FIELD_DENY_MODES:
        expected = ", ".join(sorted(FIELD_DENY_MODES))
        raise ValueError(f"Unknown field read deny mode {mode!r}; expected one of {expected}")
    return cast(FieldDenyMode, mode)


def effective_field_deny_mode(override: FieldDenyMode | None = None) -> FieldDenyMode:
    raw = override if override is not None else app_settings.REBAC_FIELD_READ_MODE
    return validate_field_deny_mode(raw)


def runtime_field_deny_mode(mode: FieldDenyMode) -> FieldDenyMode:
    """Mode the descriptor-free 0.7 engine can actually apply."""
    if mode == "raise":
        return "redact"
    return mode


def warn_raise_mode_degrades(*, stacklevel: int = 2) -> None:
    warnings.warn(
        "rebac.W008: field read deny mode 'raise' is reserved for the "
        "descriptor-based protected-fields tier and currently degrades to 'redact'.",
        RuntimeWarning,
        stacklevel=stacklevel,
    )


def backend_schema() -> Schema:
    """The active backend's installed schema, shared by the read and write field gates.

    The gates decide from the schema alone, so they never run without it: a
    backend whose ``schema()`` is missing or returns something other than a
    :class:`Schema` is a configuration error, and an exception ``schema()``
    raises propagates to the read or write that needed it.
    """
    from .backends import backend

    active_backend = backend()
    accessor = getattr(active_backend, "schema", None)
    if not callable(accessor):
        raise ImproperlyConfigured(
            f"{type(active_backend).__qualname__} has no callable schema(); the "
            "read__<field> and write__<field> gates read the installed schema through it."
        )
    result = accessor()
    if not isinstance(result, Schema):
        raise ImproperlyConfigured(
            f"{type(active_backend).__qualname__}.schema() returned "
            f"{type(result).__qualname__}, not a rebac.schema.ast.Schema; the "
            "read__<field> and write__<field> gates read the installed schema through it."
        )
    return result


def held_ids(
    active_backend: LocalBackend,
    *,
    subject: SubjectRef,
    action: str,
    model: type[models.Model],
    resource_ids: Iterable[str],
    using: str | None = None,
    origin: Origin = "other",
) -> tuple[str, ...]:
    """The supplied candidate ids on which ``subject`` holds ``action``.

    ``using`` is the alias the caller's statement runs on; a read defaults to
    the model's read alias.
    """
    resource_type = model_resource_type(model)
    if resource_type is None:
        return ()
    ids = tuple(dict.fromkeys(resource_ids))
    if not ids:
        return ()
    allowed = active_backend._held(
        origin=origin,
        subject=subject,
        action=action,
        resource_type=resource_type,
        ids=ids,
        using=using or router.db_for_read(model),
    )
    return tuple(value for value in ids if value in allowed)


def check_field_access(
    active_backend: LocalBackend,
    *,
    subject: SubjectRef,
    action: str,
    resource: ObjectRef,
    context: dict[str, Any] | None = None,
    using: str | None = None,
) -> CheckResult:
    """Route ``check_access`` through the ambient evaluator when one exists.

    ``using`` is the alias the row in question was read from. The public point
    check names no alias and decides where the backend routes it; a row read
    from another alias is decided there, by the backend itself. A row of the
    routed alias is asked the public question, through the evaluator, on that
    alias: the router is not asked again.
    """
    from .evaluator import current_evaluator

    decide_on = getattr(active_backend, "_check_on", None)
    asking: Any = nullcontext
    if using is not None and decide_on is not None:
        from .models import active_relationship_model

        if using != active_relationship_model().objects.db:
            return cast(
                CheckResult,
                decide_on(
                    using, subject=subject, action=action, resource=resource, context=context
                ),
            )
        pinned = getattr(active_backend, "_asking_on", None)
        if pinned is not None:
            asking = partial(pinned, using)
    evaluator = current_evaluator()
    with asking():
        if evaluator is None:
            return active_backend.check_access(
                subject=subject,
                action=action,
                resource=resource,
                context=context,
            )
        return evaluator.check(
            active_backend,
            subject=subject,
            action=action,
            resource=resource,
            context=context,
        )


def gated_actions(
    model: type[models.Model], definition: Definition, verb: Literal["read", "write"]
) -> frozenset[str]:
    """Declared gates that match a field on this model.

    Reads accept the projection aliases. Writes normalise the dirty field
    to its declared name before looking up the permission.
    """
    actions = field_gated_actions(definition, verb)
    if verb == "write":
        return actions.intersection(f"write__{field.name}" for field in model._meta.concrete_fields)
    return frozenset(
        action
        for action in actions
        if _model_field_name(model, action.removeprefix("read__")) is not None
    )


def gated_read_fields(model: type[models.Model]) -> frozenset[str]:
    """Field names on ``model`` protected by declared ``read__<field>`` permissions."""
    rebac_type = model_resource_type(model)
    if not rebac_type:
        return frozenset()
    definition = backend_schema().get_definition(rebac_type)
    if definition is None:
        return frozenset()
    return frozenset(
        name
        for action in gated_actions(model, definition, "read")
        if (name := _model_field_name(model, action.removeprefix("read__"))) is not None
    )


def visible_id_sets(
    *,
    model: type[models.Model],
    actor: SubjectRef,
    fields: frozenset[str],
    resource_ids: Iterable[str],
    active_backend: LocalBackend | None = None,
    using: str | None = None,
) -> dict[str, frozenset[str]]:
    """Map each gated field to its visible subset of the supplied row ids.

    Every field of the batch is decided together: one statement per distinct
    permission, memoised in the ambient evaluator scope when eligible.
    ``using`` is the alias the rows were read from; without one the decision
    is taken on the model's read alias.
    """
    rebac_type = model_resource_type(model)
    if not rebac_type or not fields:
        return {}
    if active_backend is None:
        from .backends import backend

        active_backend = backend()
    from .evaluator import current_evaluator

    candidates = tuple(dict.fromkeys(resource_ids))
    actions = tuple(f"read__{name}" for name in sorted(fields))
    using = using or router.db_for_read(model)
    evaluator = current_evaluator()
    if evaluator is None:
        answers = active_backend._held_many(
            origin="other",
            subject=actor,
            actions=actions,
            resource_type=rebac_type,
            ids=candidates,
            using=using,
        )
    else:
        answers = evaluator._held_many(
            active_backend,
            origin="other",
            subject=actor,
            model=model,
            resource_type=rebac_type,
            actions=actions,
            ids=candidates,
            using=using,
        )
    return {name: frozenset(answers[f"read__{name}"]) for name in fields}


def apply_field_visibility(
    instances: Iterable[Any],
    *,
    model: type[models.Model],
    actor: SubjectRef,
    mode: FieldDenyMode,
) -> None:
    """Redact/omit denied ``read__<field>`` values on a fetched batch.

    Each row is decided on the alias it was read from (``_state.db``): the
    statement that read it was scoped there, and a grant held on another
    database says nothing about this row.
    """
    runtime_mode = runtime_field_deny_mode(validate_field_deny_mode(mode))
    if runtime_mode == "allow":
        return
    marker = (actor, runtime_mode)
    batch = [
        inst
        for inst in instances
        if isinstance(inst, models.Model)
        and getattr(inst, "_rebac_visibility_marker", None) != marker
    ]
    if not batch:
        return
    fields = gated_read_fields(model)
    if not fields:
        return

    from .backends import backend

    active_backend = backend()
    rebac_type = model_resource_type(model)
    if not rebac_type:
        return
    for alias, rows in _by_read_alias(batch).items():
        resource_ids = [_instance_resource_id(inst) for inst in rows]
        visible = visible_id_sets(
            model=model,
            actor=actor,
            fields=fields,
            resource_ids=resource_ids,
            active_backend=active_backend,
            using=alias,
        )
        for inst, resource_id in zip(rows, resource_ids, strict=True):
            denied: set[str] = set()
            for field_name in fields:
                if resource_id in visible[field_name]:
                    continue
                if _conditional_field_is_visible(
                    active_backend,
                    actor=actor,
                    action=f"read__{field_name}",
                    resource=ObjectRef(rebac_type, resource_id),
                    using=alias,
                ):
                    continue
                denied.add(field_name)
            mark_denied_fields(inst, denied, mode=runtime_mode)
            cast(Any, inst)._rebac_visibility_marker = marker


def _by_read_alias[M: models.Model](rows: Iterable[M]) -> dict[str | None, list[M]]:
    """``rows`` by the alias each was read from; ``None`` for a row no read produced."""
    grouped: dict[str | None, list[M]] = {}
    for row in rows:
        grouped.setdefault(row._state.db, []).append(row)
    return grouped


def omitted_fields(instance: models.Model) -> frozenset[str]:
    """Fields serializers should omit; reads only the loaded instance's markers."""
    return frozenset(getattr(instance, "_rebac_omitted_fields", ()) or ())


def redacted_fields(instance: models.Model) -> frozenset[str]:
    """Names hidden by field-read enforcement on this loaded instance.

    Unmarked models have no redacted fields. The immutable result describes the
    fetched instance, without evaluating permissions or issuing a query.
    """
    return frozenset(getattr(instance, "_rebac_redacted_fields", frozenset()) or frozenset())


def mark_denied_fields(
    instance: models.Model,
    fields: Iterable[str],
    *,
    mode: FieldDenyMode,
) -> None:
    field_set = frozenset(fields)
    if not field_set:
        return
    _remember_resource_id(instance)
    for field_name in field_set:
        setattr(instance, field_name, None)
        _scrub_loaded_value(instance, field_name)
    redacted = set(redacted_fields(instance))
    redacted.update(field_set)
    instance._rebac_redacted_fields = frozenset(redacted)  # type: ignore[attr-defined]
    if (
        getattr(instance, "_rebac_reader", None) is not None
        and getattr(instance, "_rebac_actor", None) is None
    ) or "_rebac_unassigned_redactions" in vars(instance):
        # Native reached rows keep ambient write authority. Remember placeholders,
        # never their hidden values; RebacMixin observes subsequent assignments.
        unassigned: set[str] = set(getattr(instance, "_rebac_unassigned_redactions", ()))
        unassigned.update(field_set)
        instance._rebac_unassigned_redactions = frozenset(unassigned)  # type: ignore[attr-defined]
    from .relation_loading import hide_denied_related_instances

    hide_denied_related_instances(instance)
    if mode == "omit":
        omitted = set(getattr(instance, "_rebac_omitted_fields", frozenset()) or frozenset())
        omitted.update(field_set)
        instance._rebac_omitted_fields = frozenset(omitted)  # type: ignore[attr-defined]


def _model_field_name(model: type[models.Model], name: str) -> str | None:
    if name == "pk":
        pk = model._meta.pk
        return pk.name if pk is not None else None
    try:
        field = model._meta.get_field(name)
    except FieldDoesNotExist:
        for candidate in model._meta.concrete_fields:
            if getattr(candidate, "attname", None) == name:
                return candidate.name
        return None
    if not getattr(field, "concrete", False):
        return None
    return field.name


def projection_field_names(
    model: type[models.Model],
    raw_fields: Iterable[Any] | None,
) -> frozenset[str] | None:
    """Normalise a values()/values_list() field projection to model field names.

    ``None`` means this is not a projection queryset. An empty iterable means
    ``values()`` with no explicit field list, which projects every concrete
    field on the model.
    """
    if raw_fields is None:
        return None
    items = tuple(raw_fields)
    if not items:
        return frozenset(f.name for f in model._meta.concrete_fields)
    names: set[str] = set()
    for item in items:
        if not isinstance(item, str):
            continue
        local_name = item.split("__", 1)[0]
        field_name = _model_field_name(model, local_name)
        if field_name is not None:
            names.add(field_name)
    return frozenset(names)


def _instance_resource_id(instance: models.Model) -> str:
    return str(getattr(instance, resource_id_attr(instance)))


def _remember_resource_id(instance: models.Model) -> None:
    if getattr(instance, "_rebac_resource_id", None) is not None:
        return
    try:
        instance._rebac_resource_id = _instance_resource_id(instance)  # type: ignore[attr-defined]
    except Exception:  # an id that cannot be read now is read when it is needed, as in from_db
        return


def _scrub_loaded_value(instance: models.Model, field_name: str) -> None:
    loaded: dict[str, Any] | None = getattr(instance, "_rebac_loaded_values", None)
    if loaded is None:
        return
    loaded.pop(field_name, None)
    try:
        field = type(instance)._meta.get_field(field_name)
    except FieldDoesNotExist:
        return
    loaded.pop(getattr(field, "attname", field_name), None)


def _conditional_field_is_visible(
    active_backend: LocalBackend,
    *,
    actor: SubjectRef,
    action: str,
    resource: ObjectRef,
    using: str | None = None,
) -> bool:
    if app_settings.REBAC_FIELD_READ_FAIL_CLOSED_ON_CONDITIONAL:
        return False
    result = check_field_access(
        active_backend,
        subject=actor,
        action=action,
        resource=resource,
        using=using,
    )
    return result.allowed or result.result is PermissionResult.CONDITIONAL_PERMISSION
