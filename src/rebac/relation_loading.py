"""Permission-aware relation loading helpers for Django querysets."""

from __future__ import annotations

import copy
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, cast

from django.core.exceptions import FieldDoesNotExist
from django.db import models, router
from django.db.models import Prefetch, QuerySet
from django.db.models.fields.related import lazy_related_operation
from django.db.models.fields.related_descriptors import (
    ForwardManyToOneDescriptor,
    ReverseOneToOneDescriptor,
)

from ._id import resource_id_field_names
from .actors import resolve
from .backends import backend
from .conf import app_settings
from .errors import MissingActorError, PermissionDenied
from .evaluator import current_evaluator
from .field_visibility import (
    apply_field_visibility,
    effective_field_deny_mode,
    gated_read_fields,
    held_ids,
    redacted_fields,
)
from .resources import model_read_action, model_resource_type
from .schema.cache import schema_operation
from .types import FieldDenyMode, SubjectRef


def _native_relation_scope(instance: models.Model) -> tuple[SubjectRef | None, FieldDenyMode, bool]:
    """The carrying reader is traversal authority only; instance sudo never travels."""
    reader = getattr(instance, "_rebac_reader", None)
    mode = effective_field_deny_mode(
        getattr(instance, "_rebac_reader_field_deny", None)
        if reader is not None
        else getattr(instance, "_rebac_field_deny", None)
    )
    if getattr(instance, "_rebac_loaded_bypassed", False):
        return None, mode, True
    actor, bypass = resolve(
        pinned_actor=reader or getattr(instance, "_rebac_actor", None),
        mode="relation",
        strict=False,
        subject_label="Native related read",
        fail_closed=True,
    )
    return actor, mode, bypass and (app_settings.REBAC_ENABLED or actor is None)


class _RelatedFieldReads:
    """Finish Django's native to-one fetches under the carrying instance's actor.

    Django 6.1 routes lazy access (including a cache miss after refresh) through
    fetch_one, and peer/batched fetching through get_prefetch_querysets. Keep
    its lookup, router, missing-row behavior and unscoped base manager intact.
    An instance sudo pin never travels; loaded-bypass markers are read-only.
    """

    @schema_operation
    def fetch_one(self, instance: models.Model) -> None:
        native = cast(Any, self)
        cast(Any, super()).fetch_one(instance)
        actor, mode, bypass = _native_relation_scope(instance)
        if bypass:
            stamp_selected_related_instances(
                [instance],
                root_model=type(instance),
                paths=(native.field.name,),
                actor=None,
                mode=mode,
                pin=False,
                bypass=True,
            )
        if actor is None or bypass:
            return
        try:
            redact_selected_related_instances(
                [instance],
                root_model=type(instance),
                paths=(native.field.name,),
                actor=actor,
                mode=mode,
            )
        except Exception:
            # A failed admission must not leave an unchecked object cached.
            if native.field.is_cached(instance):
                native.field.delete_cached_value(instance)
            raise

    @schema_operation
    def get_prefetch_querysets(self, instances: list[Any], querysets: Any = None) -> Any:
        scopes = {id(row): _native_relation_scope(row) for row in instances}
        result = cast(Any, super()).get_prefetch_querysets(instances, querysets)
        # Explicit Prefetch querysets own their scope and materialisation; under
        # REBAC_DISPLAY_FIELDS a target their actor may not read is a display row.
        if querysets:
            return self._with_display_rows(result, instances)
        if not any(actor is not None or bypass for actor, _, bypass in scopes.values()):
            return result
        queryset, related_key, instance_key, single, cache_name, is_descriptor = result
        related = {related_key(row): row for row in queryset}
        groups: dict[tuple[SubjectRef | None, FieldDenyMode, bool], list[Any]] = {}
        instance_keys = {id(row): instance_key(row) for row in instances}
        for row in instances:
            groups.setdefault(scopes[id(row)], []).append(row)

        native = cast(Any, self)
        missing = object()
        previous = {id(row): native.field.get_cached_value(row, missing) for row in instances}
        delivered: list[models.Model] = []
        delivered_keys: dict[int, Any] = {}
        matching: dict[int, Any] = {}
        try:
            for index, ((actor, mode, bypass), roots) in enumerate(groups.items()):
                copies: dict[Any, models.Model] = {}
                for root in roots:
                    key = instance_keys[id(root)]
                    matching[id(root)] = (index, key)
                    target = related.get(key)
                    if target is not None and key not in copies:
                        if len(groups) > 1:
                            # One Django prefetch may receive rows carrying different
                            # actors. Neither their redactions nor their caches can mix.
                            original = target
                            target = copy.copy(original)
                            target.__dict__ = original.__dict__.copy()
                            target._state = copy.copy(original._state)
                            target._state.fields_cache = original._state.fields_cache.copy()
                            if "_rebac_loaded_values" in target.__dict__:
                                target.__dict__["_rebac_loaded_values"] = dict(
                                    target.__dict__["_rebac_loaded_values"]
                                )
                        copies[key] = target
                    target = copies.get(key)
                    native.field.set_cached_value(root, target)
                    if target is not None:
                        if isinstance(self, ReverseOneToOneDescriptor):
                            native.related.field.set_cached_value(target, root)
                        elif native.field.one_to_one:
                            native.field.remote_field.set_cached_value(target, root)
                if bypass:
                    stamp_selected_related_instances(
                        roots,
                        root_model=type(roots[0]),
                        paths=(native.field.name,),
                        actor=None,
                        mode=mode,
                        pin=False,
                        bypass=True,
                    )
                elif actor is not None:
                    redact_selected_related_instances(
                        roots,
                        root_model=type(roots[0]),
                        paths=(native.field.name,),
                        actor=actor,
                        mode=mode,
                    )
                for root in roots:
                    target = native.field.get_cached_value(root, None)
                    if (
                        target is not None
                        and isinstance(self, ReverseOneToOneDescriptor)
                        and _hidden_relation(target, native.related.field.name)
                    ):
                        # Several root copies can share this child. Django's
                        # forward setter clears only the child's last backref.
                        target = None
                    if target is not None and id(target) not in delivered_keys:
                        delivered.append(target)
                        delivered_keys[id(target)] = matching[id(root)]
        finally:
            # Django owns assignment, including to_attr. Temporary caches let
            # the selected-instance owner hide associations before assignment.
            for root in instances:
                cached = previous[id(root)]
                if cached is missing:
                    if native.field.is_cached(root):
                        native.field.delete_cached_value(root)
                else:
                    native.field.set_cached_value(root, cached)
        # Keep the queryset's native prefetch metadata for Django's coordinator.
        if isinstance(queryset, QuerySet):
            cast(Any, queryset)._result_cache = delivered
        else:
            queryset = delivered  # GenericForeignKey supplies a list of several target types.
        return (
            queryset,
            lambda row: delivered_keys[id(row)],
            lambda row: matching[id(row)],
            single,
            cache_name,
            is_descriptor,
        )

    def _with_display_rows(self, result: Any, instances: list[Any]) -> Any:
        """A caller-supplied to-one prefetch level, delivering what its actor may not read as display rows.

        Under ``REBAC_DISPLAY_FIELDS``, for a model that declares display fields, as a
        joined row is delivered: ``fallback`` keeps the rows the queryset reads and adds,
        as display rows, the rows its filters select that its actor does not hold;
        ``always`` delivers every row its filters select as a display row, unchecked.

        The filters are checked first: field read gates refuse them as they refuse the
        queryset's own, and a condition on anything but the key, the matching key and the
        display fields, or a subquery not scoped to the actor, is refused
        (``RebacQuerySet._guard_display_level_clauses``). The
        rows to deliver are named by one internal capture of the same queryset, narrowed
        to the missing keys and used only as an existence filter: each is read again by
        its key through the base manager, in one statement, so it carries none of the
        caller's annotations, joined rows or projection, and no read bypass. Rows are
        matched by the key read before delivery hides it, and a forward one-to-one display
        row keeps the reverse cache Django keeps. Without an actor, in a bypass, for a model
        without display fields, for a generic level or with the setting off, the level is
        unchanged.
        """
        from . import display
        from .managers import RebacQuerySet

        queryset, related_key, instance_key, single, cache_name, is_descriptor = result
        showing = display.mode()
        if not showing or not isinstance(queryset, RebacQuerySet):
            return result
        model = queryset.model
        shown_fields = display.fields(model)
        if not shown_fields:
            return result
        actor, bypass = queryset.effective_actor(strict=False)
        if actor is None or bypass:
            return result
        native = cast(Any, self)
        backref: Any = None
        if isinstance(self, ReverseOneToOneDescriptor):
            # The level's rows hold the matching key; a display row's stays hidden, so it is
            # not pointed back at its instance.
            match = tuple(native.related.field.local_related_fields)
        else:
            match = tuple(native.field.foreign_related_fields)
            if not native.field.remote_field.multiple:
                backref = native.field.remote_field
        queryset._guard_projected_field_reads(actor, False)
        queryset._guard_display_level_clauses(
            actor,
            {*shown_fields, *(field.name for field in match), *(field.attname for field in match)},
        )
        owners: dict[Any, Any] = {}
        for row in instances:
            key = instance_key(row)
            if key is not None and not (isinstance(key, tuple) and None in key):
                owners.setdefault(key, row)
        if not owners or queryset.query.is_empty():
            # No instance names a target, or the level reads none (a key its gate withdrew):
            # nothing is delivered.
            return result
        rows: list[models.Model] = []
        if showing == "fallback":
            # A one-to-one level Django already read keeps its rows and its reverse cache.
            cached = cast(Any, queryset)._result_cache
            rows = list(cached) if cached is not None else list(queryset.prefetch_related(None))
        keys = {id(row): related_key(row) for row in rows}
        missing = set(owners) - set(keys.values())
        if missing:
            capture = queryset.prefetch_related(None)._system_capture(
                reason="rebac.display.prefetch"
            )
            if len(match) == 1:
                capture = capture.filter(
                    **{f"{match[0].attname}__in": sorted(key[0] for key in missing)}
                )
            shown = [
                row
                for row in model._base_manager.db_manager(queryset.db)
                .filter(pk__in=capture.order_by().values("pk"))
                .order_by()
                if related_key(row) in missing
            ]
            # Matched by the key read now: delivery may hide the column it is read from.
            keys.update((id(row), related_key(row)) for row in shown)
            display.deliver(
                shown, model=model, actor=actor, field_mode=queryset._effective_field_mode()
            )
            if backref is not None:
                for row in shown:
                    backref.set_cached_value(row, owners[keys[id(row)]])
            rows.extend(shown)
        # Django's coordinator still runs the level's own nested lookups on every row.
        cast(Any, queryset)._result_cache = rows
        return (
            queryset,
            lambda row: keys[id(row)],
            instance_key,
            single,
            cache_name,
            is_descriptor,
        )


def relation_descriptors(
    model: type[models.Model],
) -> Iterable[tuple[type[models.Model], str, Any]]:
    """Eligible accessors, shared by preparation and the replacement system check."""
    fields = (*model._meta.local_fields, *model._meta.private_fields)
    for field in sorted(fields, key=lambda field: field.name):
        if field in model._meta.private_fields:
            from django.contrib.contenttypes.fields import GenericForeignKey

            if isinstance(field, GenericForeignKey):
                # Its target can be any model; eligibility cannot be decided statically.
                yield model, field.name, getattr(model, field.name, None)
                continue
        if not isinstance(field, models.ForeignObject):
            continue
        remote = cast(Any, field.remote_field)
        target = remote.model
        if isinstance(target, str) or not (
            model_resource_type(model) or model_resource_type(target)
        ):
            continue
        # GenericRelation has a to-many descriptor, outside this fetch protocol.
        if field.one_to_many or field.many_to_many:
            continue
        yield model, field.name, getattr(model, field.name, None)
        if field.one_to_one and not remote.hidden:
            name = remote.get_accessor_name()
            yield target, name, getattr(target, name, None)


def prepare_relation_descriptors(model: type[models.Model]) -> None:
    """Install at Django's relation-resolution boundary; no policy or database I/O."""
    descriptor_types: tuple[type[Any], ...] = (
        ForwardManyToOneDescriptor,
        ReverseOneToOneDescriptor,
    )
    if model._meta.private_fields:
        from django.contrib.contenttypes.fields import GenericForeignKeyDescriptor

        descriptor_types += (GenericForeignKeyDescriptor,)

    def resolved(source: Any, target: Any = None) -> None:
        for _, _, descriptor in relation_descriptors(source):
            if isinstance(descriptor, _RelatedFieldReads) or not isinstance(
                descriptor,
                descriptor_types,
            ):
                continue
            # Preserve the consumer subclass and Django's parent-link optimization.
            cast(Any, descriptor).__class__ = type(
                f"Rebac{type(descriptor).__name__}",
                (_RelatedFieldReads, type(descriptor)),
                {"__module__": __name__},
            )

    resolved(model)
    for field in sorted(model._meta.local_fields, key=lambda field: field.name):
        if isinstance(field, models.ForeignObject):
            lazy_related_operation(resolved, model, cast(Any, field.remote_field).model)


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
    names.update(local.name for local in getattr(field, "local_related_fields", ()))
    return bool(names & redacted_fields(instance))


def hide_denied_related_instances(instance: models.Model) -> None:
    """Clear composite/virtual forward caches when a local joining key is hidden."""
    from django.contrib.contenttypes.fields import GenericForeignKey

    for field in (*instance._meta.fields, *instance._meta.private_fields):
        if (
            isinstance(field, (models.ForeignObject, GenericForeignKey))
            and field.is_cached(instance)
            and _hidden_relation(instance, field.name)
        ):
            field.set_cached_value(instance, None)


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


@schema_operation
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
        for row in rows:
            row._rebac_reader = actor  # type: ignore[attr-defined]
            row._rebac_reader_field_deny = mode  # type: ignore[attr-defined]
        if app_settings.REBAC_ENABLED:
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
    evaluator = current_evaluator()
    held_by_model: dict[type[models.Model], set[str]] = {}
    for model, rows_by_id in protected.items():
        if showing == "always" and model in shown:
            continue
        action = model_read_action(model)
        resource_type = model_resource_type(model)
        assert resource_type is not None
        # Django creates a separate related instance for each joined root row.
        # IDs are checked once; every in-memory copy of that ID is stamped and redacted.
        # They are checked on the alias the joined rows were read from: the
        # statement that read them ran there.
        read_on: dict[str | None, list[str]] = {}
        for key, copies in rows_by_id.items():
            for alias in {row._state.db for row in copies.values()}:
                read_on.setdefault(alias, []).append(key)
        held_on = {
            alias: evaluator._held_many(
                active_backend,
                origin="other",
                subject=actor,
                model=model,
                resource_type=resource_type,
                actions=(action,),
                ids=keys,
                using=alias or router.db_for_read(model),
            )[action]
            if evaluator is not None
            else set(
                held_ids(
                    active_backend,
                    origin="other",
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
    actor: SubjectRef | None,
    mode: FieldDenyMode,
    aliases: Mapping[str, str] | None = None,
    pin: bool = True,
    bypass: bool = False,
) -> None:
    """Stamp selected to-one related objects with their reader, checking nothing.

    Before native prefetch, and when enforcement is off: joined intermediates
    carry their reader before Django continues down the relation path.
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
                if bypass:
                    row._rebac_loaded_bypassed = True  # type: ignore[attr-defined]
                elif actor is not None:
                    if pin:
                        row._rebac_actor = actor  # type: ignore[attr-defined]
                        row._rebac_field_deny = mode  # type: ignore[attr-defined]
                    else:
                        row._rebac_reader = actor  # type: ignore[attr-defined]
                        row._rebac_reader_field_deny = mode  # type: ignore[attr-defined]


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
    from django.contrib.contenttypes.fields import GenericForeignKey

    current: models.Model | None = instance
    current_model = root_model
    for index, part in enumerate(path.split("__")):
        if current is None:
            return
        aliased = (aliases or {}).get(part) if index == 0 else None
        field = None if aliased else current_model._meta.get_field(part)
        if (
            not isinstance(field, GenericForeignKey)
            and related_model_for_lookup(current_model, aliased or part) is None
        ):
            return
        cache = current.__dict__ if aliased else current._state.fields_cache
        key = part if aliased else cast(Any, field).cache_name
        if key not in cache:
            return
        related = cache[key]
        if related is None or not isinstance(related, models.Model):
            return
        resource_id = str(getattr(related, _resource_id_attr(type(related))))
        batches.setdefault(type(related), {}).setdefault(resource_id, {})[id(related)] = related
        current = related
        current_model = type(related)


def _resource_id_attr(model: type[models.Model]) -> str:
    from ._id import resource_id_attr

    return resource_id_attr(model)
