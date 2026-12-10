"""Permission-aware relation loading helpers for Django querysets."""

from __future__ import annotations

import copy
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, cast

from django.core.exceptions import FieldDoesNotExist
from django.db import models
from django.db.models import Prefetch, QuerySet

from ._id import resource_id_field_names
from .actors import resolve
from .backends import backend
from .errors import MissingActorError, PermissionDenied
from .field_visibility import (
    apply_field_visibility,
    gated_read_fields,
    held_ids,
    redacted_fields,
)
from .resources import model_resource_type
from .types import FieldDenyMode, SubjectRef


def relation_actor(queryset: Any) -> SubjectRef | None:
    """Return the actor for a related read, or ``None`` when none resolves."""
    actor, _ = _relation_scope(queryset)
    return actor


def _relation_scope(queryset: Any) -> tuple[SubjectRef | None, bool]:
    """A related read's actor and bypass; the root queryset's sudo pin never carries."""
    pinned_actor = getattr(queryset, "_rebac_actor", None)
    if pinned_actor is None:
        pinned_actor = getattr(queryset, "_rebac_relation_actor", None)
    return resolve(
        pinned_actor=pinned_actor,
        mode="relation",
        strict=False,
        subject_label="Related read",
        fail_closed=True,
    )


def selected_related_paths(
    model: type[models.Model],
    selected: Any,
    *,
    max_depth: int = 5,
    aliases: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """Flatten Django's internal ``query.select_related`` shape into paths."""
    if selected is True:
        return tuple(_default_select_related_paths(model, max_depth=max_depth))
    if isinstance(selected, dict):
        paths: list[str] = []
        _collect_select_dict_paths(model, selected, prefix="", paths=paths, aliases=aliases)
        return tuple(dict.fromkeys(paths))
    return ()


def _hidden_relation(instance: models.Model, name: str) -> bool:
    from django.contrib.contenttypes.fields import GenericForeignKey

    names = {name}
    try:
        field = instance._meta.get_field(name)
    except FieldDoesNotExist:
        return bool(names & redacted_fields(instance))
    if isinstance(field, GenericForeignKey):
        names.update((field.ct_field, field.fk_field))
    return bool(names & redacted_fields(instance))


def hide_denied_prefetch_aliases(instances: Iterable[Any], lookups: Sequence[Any]) -> None:
    """A to_attr alias must not expose the pk of a redacted foreign key.

    Django stores these aliases outside its relation caches, so assigning
    None through the FK descriptor cannot clear them. Follow only already
    loaded objects, including cached to-many intermediates; never fetch rows.
    """
    roots = [row for row in instances if isinstance(row, models.Model)]
    for lookup in lookups:
        if not isinstance(lookup, Prefetch) or lookup.to_attr is None:
            continue
        parents = roots
        parts = lookup.prefetch_through.split("__")
        for index, name in enumerate(parts):
            if index == len(parts) - 1:
                for parent in parents:
                    if _hidden_relation(parent, name):
                        setattr(parent, lookup.to_attr, None)
                break
            children = []
            for parent in parents:
                cached = parent._state.fields_cache.get(name, parent.__dict__.get(name))
                if cached is None:
                    cached = getattr(parent, "_prefetched_objects_cache", {}).get(name)
                if isinstance(cached, models.Model):
                    children.append(cached)
                else:
                    if isinstance(cached, QuerySet):
                        cached = cast(Any, cached)._result_cache
                    if isinstance(cached, (list, tuple)):
                        children.extend(row for row in cached if isinstance(row, models.Model))
            parents = children


def redact_selected_related_instances(
    instances: Iterable[Any],
    *,
    root_model: type[models.Model],
    paths: Sequence[str],
    actor: SubjectRef,
    mode: FieldDenyMode,
    aliases: Mapping[str, str] | None = None,
) -> None:
    """Apply field visibility to ordinary as well as guarded joined instances.

    Redacting a forward key clears its related-object cache through Django's
    descriptor, including its reverse one-to-one cache. FilteredRelation
    instances live under an alias outside those caches and need explicit
    hiding. No row permission is decided here; that remains the guarded loader's job.
    """
    roots = [row for row in instances if isinstance(row, models.Model)]
    _hide_filtered_aliases(roots, paths, aliases or {}, mode=mode)
    batches: dict[type[models.Model], dict[str, dict[int, models.Model]]] = {}
    for row in roots:
        for path in paths:
            _collect_cached_related(
                row, root_model=root_model, path=path, batches=batches, aliases=aliases
            )
    for model, by_id in batches.items():
        rows = [row for copies in by_id.values() for row in copies.values()]
        apply_field_visibility(rows, model=model, actor=actor, mode=mode)
    _hide_filtered_aliases(roots, paths, aliases or {}, mode=mode)


def _hide_filtered_aliases(
    roots: Iterable[models.Model],
    paths: Sequence[str],
    aliases: Mapping[str, str],
    *,
    mode: FieldDenyMode,
) -> None:
    selected = {path.split("__", 1)[0] for path in paths}
    for row in roots:
        for name in sorted(selected & aliases.keys()):
            relation = aliases[name]
            if "__" in relation:
                # Multi-hop aliases are projection-checked: the intermediate
                # instances need not have been materialised at all.
                continue
            field = row._meta.get_field(relation)
            related = row.__dict__.get(name)
            forward = getattr(field, "field", None)
            unmatched = (
                mode != "allow"
                and related is None
                and field.one_to_one
                and forward is not None
                and forward.name in gated_read_fields(forward.model)
            )
            if (
                _hidden_relation(row, relation)
                or (
                    isinstance(related, models.Model)
                    and forward is not None
                    and forward.name in redacted_fields(related)
                )
                or unmatched
            ):
                # Django leaves unmatched reverse aliases unset. Use the same
                # shape as a hidden match so hasattr() cannot reveal the link.
                setattr(row, name, None)


def guard_selected_related_instances(
    instances: Iterable[Any],
    *,
    root_model: type[models.Model],
    paths: Sequence[str],
    actor: SubjectRef | None,
    bypass: bool = False,
    mode: FieldDenyMode,
    aliases: Mapping[str, str] | None = None,
) -> None:
    """Batch-check selected to-one related objects before callers serialize them."""
    if not paths or bypass:
        return
    roots = [instance for instance in instances if isinstance(instance, models.Model)]

    def reached() -> dict[type[models.Model], dict[str, dict[int, models.Model]]]:
        """The protected related rows the roots lead to now, by model and id."""
        batches: dict[type[models.Model], dict[str, dict[int, models.Model]]] = {}
        for instance in roots:
            for path in paths:
                _collect_cached_related(
                    instance, root_model=root_model, path=path, batches=batches, aliases=aliases
                )
        return {model: rows for model, rows in batches.items() if model_resource_type(model)}

    protected = reached()
    if not protected:
        return
    if actor is None:
        raise MissingActorError(
            "rebac_select_related() loaded REBAC-bound related objects but no actor "
            "is available to check them."
        )

    from . import display

    showing = display.mode()
    shown = {model for model in protected if showing and display.fields(model)}
    if showing == "always" and shown:
        # A model that declares display fields is delivered with them, unchecked.
        for model in shown:
            rows = [row for copies in protected[model].values() for row in copies.values()]
            display.deliver(rows, model=model, actor=actor, field_mode=mode)
        # A display row's hidden foreign keys read as absent: collect what is still reached.
        protected = reached()

    active_backend = backend()
    held_by_model: dict[type[models.Model], set[str]] = {}
    for model, rows_by_id in protected.items():
        if showing == "always" and model in shown:
            continue
        action = str(getattr(model._meta, "rebac_default_action", "read"))
        # Django creates a separate related instance for each joined root row.
        # IDs are checked once; every in-memory copy of that ID is stamped and redacted.
        # They are checked on the alias the joined rows were read from: the
        # statement that read them ran there.
        read_on: dict[str | None, list[str]] = {}
        for key, copies in rows_by_id.items():
            for alias in {row._state.db for row in copies.values()}:
                read_on.setdefault(alias, []).append(key)
        held_on = {
            alias: set(
                held_ids(
                    active_backend,
                    subject=actor,
                    action=action,
                    model=model,
                    resource_ids=keys,
                    using=alias,
                )
            )
            for alias, keys in read_on.items()
        }
        held_by_model[model] = {
            key
            for key, copies in rows_by_id.items()
            if all(key in held_on[row._state.db] for row in copies.values())
        }
    if showing == "fallback":
        # A row the actor does not hold, of a model with display fields, is shown with them.
        delivered = False
        for model in shown & held_by_model.keys():
            rows = [
                row
                for key, copies in protected[model].items()
                if key not in held_by_model[model]
                for row in copies.values()
            ]
            if rows:
                display.deliver(rows, model=model, actor=actor, field_mode=mode)
                delivered = True
        if delivered:
            protected = reached()
    for model, allowed in held_by_model.items():
        if showing == "fallback" and model in shown:
            continue
        denied = sorted(set(protected.get(model, {})) - allowed)
        if denied:
            sample = ", ".join(denied[:5])
            raise PermissionDenied(
                f"select_related({model.__name__}) loaded {len(denied)} "
                f"related row(s) outside actor scope (e.g. {sample})."
            )
    for model, allowed in held_by_model.items():
        rows = [
            row
            for key, copies in protected.get(model, {}).items()
            if key in allowed
            for row in copies.values()
        ]
        for row in rows:
            row._rebac_actor = actor  # type: ignore[attr-defined]
            row._rebac_field_deny = mode  # type: ignore[attr-defined]
        apply_field_visibility(rows, model=model, actor=actor, mode=mode)


def stamp_selected_related_instances(
    instances: Iterable[Any],
    *,
    root_model: type[models.Model],
    paths: Sequence[str],
    actor: SubjectRef,
    mode: FieldDenyMode,
    aliases: Mapping[str, str] | None = None,
) -> None:
    """Stamp selected to-one related objects with their reader, checking nothing.

    For ``REBAC_ENABLED = False``: the rows a join loaded carry the
    reader the root rows carry.
    """
    batches: dict[type[models.Model], dict[str, dict[int, models.Model]]] = {}
    for instance in instances:
        if not isinstance(instance, models.Model):
            continue
        for path in paths:
            _collect_cached_related(
                instance, root_model=root_model, path=path, batches=batches, aliases=aliases
            )
    for rows_by_id in batches.values():
        for copies in rows_by_id.values():
            for row in copies.values():
                row._rebac_actor = actor  # type: ignore[attr-defined]
                row._rebac_field_deny = mode  # type: ignore[attr-defined]


def scope_prefetch_lookups(
    model: type[models.Model],
    lookups: Sequence[Any],
    *,
    actor: SubjectRef | None,
    mode: FieldDenyMode | None,
) -> tuple[Any, ...]:
    """Turn bare protected prefetches into actor-scoped ``Prefetch`` objects."""
    scoped: dict[str, Any] = {}
    for lookup in lookups:
        if lookup is None:
            scoped.clear()
            scoped[""] = lookup
            continue
        if isinstance(lookup, str):
            prefixes = protected_lookup_prefixes(model, lookup)
            if prefixes:
                for path, target in prefixes:
                    _remember_prefetch(
                        scoped,
                        Prefetch(
                            path,
                            queryset=_scoped_queryset_for_prefetch(
                                target,
                                queryset=None,
                                actor=actor,
                                mode=mode,
                            ),
                        ),
                        inherits_actor=True,
                    )
            _remember_prefetch(scoped, lookup)
            continue
        if isinstance(lookup, Prefetch):
            prefixes = protected_lookup_prefixes(model, lookup.prefetch_through)
            if prefixes:
                final_path = lookup.prefetch_through
                for path, target in prefixes:
                    if path == final_path:
                        inherits_actor = lookup.queryset is None or not queryset_has_rebac_scope(
                            lookup.queryset
                        )
                        copied = copy.copy(lookup)
                        copied.queryset = _scoped_queryset_for_prefetch(
                            target,
                            queryset=lookup.queryset,
                            actor=actor,
                            mode=mode,
                        )
                        _remember_prefetch(scoped, copied, inherits_actor=inherits_actor)
                    else:
                        _remember_prefetch(
                            scoped,
                            Prefetch(
                                path,
                                queryset=_scoped_queryset_for_prefetch(
                                    target,
                                    queryset=None,
                                    actor=actor,
                                    mode=mode,
                                ),
                            ),
                            inherits_actor=True,
                        )
            _remember_prefetch(scoped, lookup)
            continue
        _remember_prefetch(scoped, lookup)
    return tuple(scoped.values())


def protected_lookup_prefixes(
    model: type[models.Model],
    lookup: str,
) -> tuple[tuple[str, type[models.Model]], ...]:
    """Return protected relation prefixes along a lookup path."""
    current = model
    prefixes: list[tuple[str, type[models.Model]]] = []
    path_parts: list[str] = []
    for part in lookup.split("__"):
        if not part:
            return ()
        try:
            field = current._meta.get_field(part)
        except FieldDoesNotExist:
            return ()
        related = getattr(field, "related_model", None)
        if related is None:
            return ()
        current = cast(type[models.Model], related)
        path_parts.append(part)
        if model_resource_type(current):
            prefixes.append(("__".join(path_parts), current))
    return tuple(prefixes)


def _remember_prefetch(
    scoped: dict[str, Any], lookup: Any, *, inherits_actor: bool = False
) -> None:
    if inherits_actor and isinstance(lookup, Prefetch):
        # Its actor comes from the root queryset: with_actor() re-pins it.
        lookup.__dict__["_rebac_inherits_actor"] = True
    if isinstance(lookup, Prefetch):
        key = lookup.prefetch_to
    elif isinstance(lookup, str):
        key = lookup
    else:
        key = f"#{len(scoped)}"
    existing = scoped.get(key)
    if existing is None or isinstance(existing, str):
        scoped[key] = lookup


def rebind_prefetch_actor(lookups: Sequence[Any], actor: SubjectRef) -> tuple[Any, ...]:
    """Re-pin the protected prefetches whose actor comes from their root queryset."""
    rebound: list[Any] = []
    for lookup in lookups:
        if isinstance(lookup, Prefetch) and getattr(lookup, "_rebac_inherits_actor", False):
            with_actor = getattr(lookup.queryset, "with_actor", None)
            if callable(with_actor):
                copied = copy.copy(lookup)
                copied.queryset = cast(QuerySet[Any], with_actor(actor))
                rebound.append(copied)
                continue
        rebound.append(lookup)
    return tuple(rebound)


def related_model_for_lookup(
    model: type[models.Model],
    lookup: str,
) -> type[models.Model] | None:
    """Resolve the final related model for a Django relation lookup path."""
    current = model
    for part in lookup.split("__"):
        if not part:
            return None
        try:
            field = current._meta.get_field(part)
        except FieldDoesNotExist:
            return None
        related = getattr(field, "related_model", None)
        if related is None:
            return None
        current = cast(type[models.Model], related)
    return current


def queryset_has_rebac_scope(queryset: Any) -> bool:
    return bool(
        getattr(queryset, "_rebac_actor", None) is not None
        or getattr(queryset, "_rebac_sudo_reason", None) is not None
    )


def _scoped_queryset_for_prefetch[M: models.Model](
    model: type[M],
    *,
    queryset: QuerySet[M] | None,
    actor: SubjectRef | None,
    mode: FieldDenyMode | None,
) -> QuerySet[M]:
    if queryset is None:
        queryset = model._default_manager.all()
    elif not hasattr(queryset, "with_actor") and model_resource_type(model):
        pk = model._meta.pk
        if pk is not None:
            base = model._default_manager.all()
            queryset = base.filter(**{f"{pk.attname}__in": queryset.values(pk.attname)})

    if actor is not None and not queryset_has_rebac_scope(queryset):
        with_actor = getattr(queryset, "with_actor", None)
        if callable(with_actor):
            queryset = cast(QuerySet[M], with_actor(actor))
    if mode is not None and getattr(queryset, "_rebac_field_deny", None) is None:
        on_field_deny = getattr(queryset, "on_field_deny", None)
        if callable(on_field_deny):
            queryset = cast(QuerySet[M], on_field_deny(mode))
    return _ensure_resource_id_loaded(queryset, model)


def _ensure_resource_id_loaded[M: models.Model](
    queryset: QuerySet[M],
    model: type[M],
) -> QuerySet[M]:
    if not model_resource_type(model):
        return queryset
    fields, defer = queryset.query.deferred_loading
    if defer or not fields:
        return queryset
    attr = _resource_id_attr(model)
    if "." in attr:
        return queryset
    wanted = set(fields)
    wanted.update(resource_id_field_names(model, attr))
    return queryset.only(*wanted)


def _collect_select_dict_paths(
    model: type[models.Model],
    selected: dict[str, Any],
    *,
    prefix: str,
    paths: list[str],
    aliases: Mapping[str, str] | None = None,
) -> None:
    current_model = model
    for name, nested in selected.items():
        path = f"{prefix}__{name}" if prefix else name
        paths.append(path)
        target = related_model_for_lookup(current_model, (aliases or {}).get(name, name))
        if target is not None and isinstance(nested, dict) and nested:
            _collect_select_dict_paths(target, nested, prefix=path, paths=paths)


def _default_select_related_paths(
    model: type[models.Model],
    *,
    max_depth: int,
    prefix: str = "",
    seen: frozenset[type[models.Model]] = frozenset(),
) -> list[str]:
    if max_depth <= 0 or model in seen:
        return []
    paths: list[str] = []
    next_seen = seen | {model}
    for field in model._meta.get_fields():
        if getattr(field, "auto_created", False):
            continue
        if not getattr(field, "is_relation", False):
            continue
        if not (getattr(field, "many_to_one", False) or getattr(field, "one_to_one", False)):
            continue
        if getattr(field, "null", False):
            continue
        related = getattr(field, "related_model", None)
        if related is None:
            continue
        name = field.name
        path = f"{prefix}__{name}" if prefix else name
        paths.append(path)
        paths.extend(
            _default_select_related_paths(
                cast(type[models.Model], related),
                max_depth=max_depth - 1,
                prefix=path,
                seen=next_seen,
            )
        )
    return paths


def _collect_cached_related(
    instance: models.Model,
    *,
    root_model: type[models.Model],
    path: str,
    batches: dict[type[models.Model], dict[str, dict[int, models.Model]]],
    aliases: Mapping[str, str] | None = None,
) -> None:
    current: models.Model | None = instance
    current_model = root_model
    for index, part in enumerate(path.split("__")):
        if current is None:
            return
        aliased = (aliases or {}).get(part) if index == 0 else None
        target = related_model_for_lookup(current_model, aliased or part)
        if target is None:
            return
        cache = current.__dict__ if aliased else current._state.fields_cache
        if part not in cache:
            return
        related = cache[part]
        if related is None or not isinstance(related, models.Model):
            return
        rebac_type = model_resource_type(type(related))
        if rebac_type:
            resource_id = str(getattr(related, _resource_id_attr(type(related))))
            batches.setdefault(type(related), {}).setdefault(resource_id, {})[id(related)] = related
        current = related
        current_model = type(related)


def _resource_id_attr(model: type[models.Model]) -> str:
    from ._id import resource_id_attr

    return resource_id_attr(model)
