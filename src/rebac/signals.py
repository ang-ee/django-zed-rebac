"""Explicit-sender lifecycle hooks for writes that bypass model/queryset owners."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from itertools import batched
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, cast
from weakref import WeakKeyDictionary, WeakSet

from django.apps import apps
from django.db import connections, models, router
from django.db.models import Model, Q
from django.db.models.deletion import Collector, get_candidate_relations_to_delete
from django.db.models.functions import Cast
from django.db.models.signals import (
    class_prepared,
    m2m_changed,
    post_delete,
    post_save,
    pre_delete,
    pre_save,
)
from django.dispatch import receiver

from .actors import current_actor, model_can_resolve_subject, model_identities
from .audit import audit_denials
from .codec import identity_codec
from .conf import app_settings
from .errors import LineageValidationError, PermissionDenied
from .field_backing import ResolvedLineageBacking
from .resources import model_resource_type, to_object_ref
from .types import ObjectRef, SubjectRef

if TYPE_CHECKING:
    from .watch import GatePolicy, WatchSpec

# Weak sets retain no isolated app registry after its classes disappear.
_owned: WeakSet[type[Model]] = WeakSet()
_subjects: WeakSet[type[Model]] = WeakSet()
_tracked: WeakSet[type[Model]] = WeakSet()
_throughs: WeakSet[type[Model]] = WeakSet()
_through_candidates: WeakSet[type[Model]] = WeakSet()
# Models a foreign key with a value-writing ``on_delete`` points at (``_connect_value_targets``).
_value_targets: WeakSet[type[Model]] = WeakSet()

# The ``on_delete`` handlers that remove the dependant rows or leave or refuse
# them. Any other one, ``SET_NULL``, ``SET_DEFAULT``, ``SET()``, a custom
# handler, ``DB_SET_NULL`` or ``DB_SET_DEFAULT``, writes a value into them.
_REMOVING_OR_KEEPING = frozenset(
    {models.CASCADE, models.DB_CASCADE, models.PROTECT, models.RESTRICT, models.DO_NOTHING}
)


class _PreGatedThroughWrite:
    """The through pairs a related-manager call already gated.

    Only these exact rows skip the per-row gates while the call runs; any other
    through row written during it, for example by a consumer ``m2m_changed``
    handler, is gated on its own.
    """

    __slots__ = ("pairs", "through")

    def __init__(self, through: type[Model], pairs: set[tuple[Any, Any]]) -> None:
        self.through = through
        self.pairs = frozenset(pairs)

    def covers(
        self,
        sender: type[Model],
        instance: Any,
        reverse: bool,
        pk_set: set[Any] | None,
        using: str,
    ) -> bool:
        if sender is not self.through:
            return False
        return _through_pairs(sender, instance, reverse, pk_set, using) <= self.pairs

    def covers_row(self, row: Model) -> bool:
        if type(row)._meta.concrete_model is not self.through._meta.concrete_model:
            return False
        fields = [
            field for field in self.through._meta.fields if isinstance(field, models.ForeignKey)
        ]
        return tuple(getattr(row, field.attname) for field in fields) in self.pairs


_related_m2m_write: ContextVar[_PreGatedThroughWrite | None] = ContextVar(
    "rebac_related_m2m_write", default=None
)


def _through_pairs(
    sender: type[Model],
    instance: Any,
    reverse: bool,
    pk_set: set[Any] | None,
    using: str,
) -> set[tuple[Any, Any]]:
    """The through rows ``(fk_a, fk_b)``, in field order, a signal is about."""
    return _through_edges(sender, instance, reverse, pk_set, using)[0]


def _through_edges(
    sender: type[Model],
    instance: Any,
    reverse: bool,
    pk_set: set[Any] | None,
    using: str,
) -> tuple[set[tuple[Any, Any]], set[Any]]:
    """The through pairs of a related-manager signal and the other-side ids."""
    fields = [field for field in sender._meta.fields if isinstance(field, models.ForeignKey)]
    instance_model = instance._meta.concrete_model
    assert instance_model is not None
    # A multi-table child writes through its parent's M2M, so match by lineage.
    own = [
        field
        for field in fields
        if (target := field.remote_field.model._meta.concrete_model) is not None
        and issubclass(instance_model, target)
    ]
    if not own:
        return set(), set()
    instance_field = fields[1 if reverse else 0] if len(own) == len(fields) else own[0]
    other_field = next(field for field in fields if field is not instance_field)
    other_ids = (
        pk_set
        if pk_set is not None
        else set(
            sender._base_manager.using(using)
            .filter(**{instance_field.attname: instance.pk})
            .values_list(other_field.attname, flat=True)
        )
    )
    if instance_field is fields[0]:
        pairs = {(instance.pk, other) for other in other_ids}
    else:
        pairs = {(other, instance.pk) for other in other_ids}
    owner_meta = getattr(sender._meta.auto_created, "_meta", None)
    if owner_meta is not None and any(
        m2m.remote_field.through is sender and m2m.remote_field.symmetrical
        for m2m in cast(Any, owner_meta).local_many_to_many
    ):
        # Django writes the mirror row of a symmetrical self-M2M in the same call.
        pairs |= {(b, a) for a, b in pairs}
    return pairs, set(other_ids)


def tracked_model(model: type[Model]) -> bool:
    """Static tracking eligibility; no schema/backend/database access."""
    from django.conf import settings

    from .mixins import RebacTrackedMixin

    if issubclass(model, RebacTrackedMixin):
        return True
    labels = {settings.AUTH_USER_MODEL.lower(), "auth.group"}
    # A list or tuple of str labels; any other value raises (rebac.E018) at the first model class
    # prepared after this module loads, or in ready(): django.setup() stops.
    labels.update(label.lower() for label in app_settings.REBAC_TRACKED_MODELS)
    return any(
        hasattr(base, "_meta") and base._meta.label_lower in labels for base in model.__mro__
    )


def tracked_through(model: type[Model]) -> bool:
    return bool(model._meta.auto_created) and any(
        isinstance(field.remote_field.model, type) and tracked_model(field.remote_field.model)
        for field in model._meta.fields
        if isinstance(field, models.ForeignKey)
    )


def _connect(signal: Any, handler: Any, model: type[Model]) -> None:
    # Only callers that just changed membership connect. Repeated connect()
    # would clear Django's project-wide per-sender cache even with a stable UID.
    signal.connect(handler, sender=model, weak=False, dispatch_uid=handler.__name__)


def connect_owned_model(model: type[Model]) -> None:
    if model._meta.abstract or model in _owned:
        return
    _owned.add(model)
    _connect(pre_delete, _rebac_pre_delete, model)
    connect_subject_model(model)


def connect_subject_model(model: type[Model]) -> None:
    if model._meta.abstract or model in _subjects:
        return
    _subjects.add(model)
    _connect(post_delete, _rebac_cascade_resource, model)
    # Decorators run after class_prepared. Cover any subclasses already present.
    for child in model.__subclasses__():
        if hasattr(child, "_meta"):
            connect_subject_model(child)


def _register_model(model: type[Model]) -> None:
    from .actors import _subject_registry
    from .mixins import RebacTrackedMixin
    from .relation_loading import prepare_relation_descriptors

    if model._meta.abstract:
        return
    from .watch import model_is_watched

    watched = app_settings.REBAC_EVALUATOR_SCOPE_REUSE and model_is_watched(None, model)
    # Only validated backing models get fallback listeners; never library tables.
    # Owned saves/M2M writes already finish in model_write. Keep post_delete for
    # collector cascades even when the collector's root is not itself watched.
    owned = model in _owned or model in _throughs
    for signal in (post_save, post_delete, m2m_changed):
        needed = watched and (
            (signal is post_delete and not model._meta.auto_created)
            or (signal is not post_delete and not owned)
        )
        if needed:
            _connect(signal, _scope_reuse_changed, model)
        else:
            signal.disconnect(sender=model, dispatch_uid=_scope_reuse_changed.__name__)
    prepare_relation_descriptors(model)
    # Owned classes connect in RebacModelBase after metadata is installed.
    if not issubclass(model, RebacTrackedMixin) and tracked_model(model):
        if model not in _tracked:
            _tracked.add(model)
            _connect(pre_save, _tracked_pre_save, model)
            _connect(pre_delete, _rebac_pre_delete, model)
            connect_subject_model(model)  # also finishes non-identity tracked deletes
    # Avoid get_user_model() during class preparation; labels/lineage suffice.
    if any(base in _subject_registry for base in model.__mro__):
        connect_subject_model(model)
    if model._meta.auto_created:
        _through_candidates.add(model)
    for through in tuple(_through_candidates):
        eligible = tracked_through(through)
        if not eligible and through._meta.apps is model._meta.apps and tracked_model(model):
            # class_prepared runs just before registry insertion and lazy FK
            # resolution. Match a pending string endpoint to this known class.
            eligible = any(
                isinstance(field.remote_field.model, str)
                and (
                    field.remote_field.model
                    if "." in field.remote_field.model
                    else f"{through._meta.app_label}.{field.remote_field.model}"
                ).lower()
                == model._meta.label_lower
                for field in through._meta.fields
                if isinstance(field, models.ForeignKey)
            )
        if eligible and through not in _throughs:
            _throughs.add(through)
            _connect(m2m_changed, _tracked_m2m, through)


def connect_tracked_signals() -> None:
    """Install the static sender superset from the registry only."""
    # Setting overrides may remove tracked classes; update only changed senders.
    for model in tuple(_tracked):
        if not tracked_model(model):
            pre_save.disconnect(sender=model, dispatch_uid=_tracked_pre_save.__name__)
            if model not in _value_targets:
                pre_delete.disconnect(sender=model, dispatch_uid=_rebac_pre_delete.__name__)
            _tracked.discard(model)
            if not model_can_resolve_subject(model):
                post_delete.disconnect(sender=model, dispatch_uid="_rebac_cascade_resource")
                _subjects.discard(model)
    for model in tuple(_throughs):
        if not tracked_through(model):
            m2m_changed.disconnect(sender=model, dispatch_uid="_tracked_m2m")
            _throughs.discard(model)
    for model in apps.get_models(include_auto_created=True):
        _register_model(model)
    _connect_value_targets()
    _own_through_managers()
    _wrap_related_m2m_writes()
    _wrap_related_fk_writes()


def _connect_value_targets() -> None:
    """Gate the deletes of every model a foreign key with a value-writing ``on_delete`` points at.

    Django applies such an ``on_delete`` to the dependants as an update, or
    the database does, with no signal for the dependant rows: only a receiver
    of the deleted model sees the delete. Each such model, its proxies
    included, gets the receiver a tracked third-party model has, whatever its
    tracking; an owned or tracked model already has it. The set is read from
    the registry's foreign keys, not from a policy: whether a column is
    watched is decided by the policy in force when the delete runs.
    """
    targets = {
        field.related_model._meta.concrete_model
        for model in apps.get_models()
        for field in model._meta.local_fields
        if isinstance(field, models.ForeignKey)
        and field.remote_field.on_delete not in _REMOVING_OR_KEEPING
    }
    for model in apps.get_models():
        if model._meta.concrete_model in targets and model not in _value_targets:
            _value_targets.add(model)
            if model not in _owned and model not in _tracked:
                _connect(pre_delete, _rebac_pre_delete, model)


def _own_through_managers() -> None:
    from .managers import TrackedManager

    for through in tuple(_throughs):
        if getattr(through, "_rebac_owned_through_manager", False):
            continue
        through._meta.local_managers = [
            manager for manager in through._meta.local_managers if manager.name != "objects"
        ]
        through.add_to_class("objects", TrackedManager())
        through.add_to_class("_rebac_base", TrackedManager())
        through._meta.base_manager_name = "_rebac_base"
        through.add_to_class("save_base", _through_save_base)
        through.add_to_class("delete", _through_delete)
        cast(Any, through._meta)._expire_cache()
        cast(Any, through)._rebac_owned_through_manager = True


def _through_save_base(
    self: Model,
    raw: bool = False,
    force_insert: Any = False,
    force_update: bool = False,
    using: str | None = None,
    update_fields: Iterable[str] | None = None,
) -> None:
    """The save owner of an automatically created through model.

    Django sends no ``pre_save`` for such a model, so the gate runs here,
    before the SQL: a new row is gated as an insert of its pair, a loaded row
    as an update of the stored row to the values it carries.
    """
    from .actors import bypassing
    from .watch import model_write

    alias = using or router.db_for_write(type(self), instance=self)
    with audit_denials(), model_write(model=type(self), using=alias):
        if not raw and not bypassing():
            if self._state.adding:
                _gate_backed_rows([self], using=alias)
            else:
                names = set(update_fields) if update_fields is not None else None
                values = {
                    field.attname: getattr(self, field.attname)
                    for field in self._meta.concrete_fields
                    if not field.primary_key
                    and (names is None or {field.name, field.attname} & names)
                }
                rows = _stored(type(self), alias).filter(pk=self.pk)
                for name, value in _gate_backed_update(rows, values, keys=[self.pk]).items():
                    setattr(self, name, value)
        Model.save_base(self, raw, force_insert, force_update, alias, update_fields)


def _through_delete(
    self: Model, using: str | None = None, keep_parents: bool = False
) -> tuple[int, dict[str, int]]:
    """The delete owner of an automatically created through model.

    Django sends no ``pre_delete`` for such a model; the stored pair is gated
    as a removal before the SQL.
    """
    from .actors import bypassing
    from .watch import model_write

    alias = using or router.db_for_write(type(self), instance=self)
    with audit_denials(), model_write(model=type(self), using=alias):
        _gate_backed_rows(
            _stored(type(self), alias).filter(pk=self.pk),
            using=alias,
            deleting=True,
            bypass=bypassing(),
        )
        return Model.delete(self, using=alias, keep_parents=keep_parents)


def _wrap_related_fk_writes() -> None:
    """Run reverse foreign key and GenericRelation manager writes under the source instance's actor.

    Django's ``add(bulk=True)``, ``remove()``, ``clear()`` and ``set()`` write
    through the related model's managers, whose gates resolve the ambient
    actor. The actor pinned on the manager's instance becomes that ambient
    actor for the call, with no ambient ``sudo()`` in effect, so the pin
    outranks both. An instance without a pin leaves the ambient state as it
    is; an instance's ``sudo()`` never reaches the manager. Django's router
    ``instance`` hint carries no authority.
    """
    from django.contrib.contenttypes.fields import GenericRelation

    from .actors import _as_actor_only
    from .mixins import RebacMixin

    descriptors: list[Any] = []
    for source in apps.get_models():
        if tracked_model(source):
            descriptors.extend(
                getattr(field.remote_field.model, field.remote_field.get_accessor_name(), None)
                for field in source._meta.local_fields
                if isinstance(field, models.ForeignKey) and not field.remote_field.hidden
            )
        descriptors.extend(
            getattr(source, field.name, None)
            for field in source._meta.private_fields
            if isinstance(field, GenericRelation) and tracked_model(field.related_model)
        )
    for descriptor in descriptors:
        manager_class = getattr(descriptor, "related_manager_cls", None)
        if manager_class is None or manager_class.__dict__.get("_rebac_fk_gate_wrapped"):
            continue
        for operation in ("add", "remove", "clear", "set"):
            original = getattr(manager_class, operation, None)
            if original is None:
                continue

            def guarded(self: Any, *args: Any, _original: Any = original, **kwargs: Any) -> Any:
                owner = self.instance
                actor = owner.actor() if isinstance(owner, RebacMixin) else None
                scope = _as_actor_only(actor) if actor is not None else nullcontext()
                with audit_denials(), scope:
                    return _original(self, *args, **kwargs)

            setattr(manager_class, operation, guarded)
        manager_class._rebac_fk_gate_wrapped = True


def _wrap_related_m2m_writes() -> None:
    """Preflight related-manager calls outside Django's internal atomic block.

    The call itself runs as the actor pinned on the manager's instance, with
    no ambient ``sudo()`` in effect, as a reverse foreign key manager's does
    (``_wrap_related_fk_writes``): the writes Django and a consumer's
    ``m2m_changed`` receiver make during it are gated as that actor's.
    """
    for source in apps.get_models():
        for field in source._meta.local_many_to_many:
            through = field.remote_field.through
            if through not in _throughs:
                continue
            target = field.remote_field.model
            descriptors = [getattr(source, field.name)]
            accessor = field.remote_field.get_accessor_name()
            if accessor and hasattr(target, accessor):
                descriptors.append(getattr(target, accessor))
            for descriptor in descriptors:
                manager_class = descriptor.related_manager_cls
                if manager_class.__dict__.get("_rebac_edge_gate_wrapped"):
                    continue
                for operation in ("add", "remove", "clear", "set"):
                    original = getattr(manager_class, operation)

                    def guarded(
                        self: Any,
                        *args: Any,
                        _original: Any = original,
                        _operation: str = operation,
                        **kwargs: Any,
                    ) -> Any:
                        with audit_denials():
                            gated_pairs: set[tuple[Any, Any]] = set()
                            # Where Django's own call will write the through
                            # rows: the manager's ``db`` is a read alias, and
                            # takes no hint from the instance.
                            using = router.db_for_write(self.through, instance=self.instance)
                            if _operation in {"clear", "set"}:
                                gated_pairs |= _gate_m2m(
                                    self.through,
                                    self.instance,
                                    self.reverse,
                                    self.model,
                                    None,
                                    using,
                                )
                            if _operation != "clear":
                                values = (
                                    tuple(args[0] if args else kwargs["objs"])
                                    if _operation == "set"
                                    else args
                                )
                                ids = {getattr(value, "pk", value) for value in values}
                                gated_pairs |= _gate_m2m(
                                    self.through,
                                    self.instance,
                                    self.reverse,
                                    self.model,
                                    ids,
                                    using,
                                )
                                if _operation == "set":
                                    if args:
                                        args = (values, *args[1:])
                                    else:
                                        kwargs["objs"] = values
                            from .actors import _as_actor_only
                            from .mixins import RebacMixin

                            carried = (
                                self.instance.actor()
                                if isinstance(self.instance, RebacMixin)
                                else None
                            )
                            scope = (
                                _as_actor_only(carried) if carried is not None else nullcontext()
                            )
                            # Only the pairs gated above are exempt from the
                            # per-row gates below; a consumer m2m_changed
                            # handler writing other through rows during the
                            # call is gated like any other write.
                            token = _related_m2m_write.set(
                                _PreGatedThroughWrite(self.through, gated_pairs)
                            )
                            try:
                                with scope:
                                    return _original(self, *args, **kwargs)
                            finally:
                                _related_m2m_write.reset(token)

                    setattr(manager_class, operation, guarded)
                manager_class._rebac_edge_gate_wrapped = True


@receiver(class_prepared, dispatch_uid="rebac.model_prepared")
def _model_prepared(sender: type[Model], **kwargs: Any) -> None:
    _register_model(sender)
    # A through model can be prepared before its endpoint finishes resolving.
    # Revisit local M2M fields once the endpoint is prepared (no registry query).
    for field in sender._meta.local_many_to_many:
        through = field.remote_field.through
        if isinstance(through, type):
            _register_model(through)


def _scope_reuse_changed(
    sender: type[Model], *, using: str, action: str | None = None, **kwargs: Any
) -> None:
    """A completed ORM backing write invalidates the existing decision generation."""
    if not app_settings.REBAC_EVALUATOR_SCOPE_REUSE:
        return
    if action is not None and action not in {"post_add", "post_remove", "post_clear"}:
        return
    from .watch import _open, model_is_watched

    if not model_is_watched(None, sender):
        return
    held = _open.get()
    if using in held:
        # A collector or third-party callback can write a watched model even
        # when the owning write's root is not watched. Its owner finishes once.
        _open.set({**held, using: (held[using][0], True)})
    else:
        from .backends.local import mark_relationships_changed

        mark_relationships_changed(using=using)


def _current_watch(
    sender: type[Model],
    using: str,
    names: Iterable[str] | None = None,
) -> bool:
    from .models import active_relationship_model
    from .watch import gate_policy, model_is_watched

    if not router.allow_migrate_model(using, active_relationship_model()):
        return False
    policy = gate_policy(using)
    return policy is not None and model_is_watched(policy.watched, sender, names)


def _stored(model: type[Model], using: str) -> models.QuerySet[Any]:
    """The model's rows as a gate reads them before the write that follows.

    A gate decides on the stored values and the write then replaces them.
    Inside a transaction the rows are locked, so that no other writer changes
    them between the decision and the write.
    """
    rows = model._base_manager.using(using).order_by("pk")
    connection = connections[using]
    if connection.features.has_select_for_update and connection.in_atomic_block:
        return rows.select_for_update()
    return rows


def cleanup_identities(
    identities: Iterable[ObjectRef], *, using: str, actor: SubjectRef | None = None
) -> None:
    """Remove the tuples that name deleted objects, at either end."""
    from django.db import transaction

    from .audit import audit_enabled
    from .backends.local import mark_relationships_changed
    from .models import RebacResource, active_relationship_model
    from .models.relationship import (
        RelationshipQuerySet,
        RelationshipRegistryQuerySet,
        _identity_query,
    )
    from .relationships import _delete_audited

    identities = sorted(set(identities), key=str)
    if not identities or not router.allow_migrate_model(using, active_relationship_model()):
        return
    # One collection delete is one operation: every batch shares its decision.
    auditing = audit_enabled()
    with transaction.atomic(using=using):
        for batch in batched(identities, 200, strict=False):
            rows = cast(
                RelationshipQuerySet | RelationshipRegistryQuerySet,
                active_relationship_model().objects.using(using),
            ).referencing(batch)
            _delete_audited(rows, actor=actor, auditing=auditing)
            if app_settings.REBAC_LOCAL_BACKEND_STORAGE == "registry":
                # A registry resource row is the identity; its tuples cascade.
                RebacResource.objects.using(using).filter(
                    _identity_query(batch, include_subjects=False)
                ).delete()
        mark_relationships_changed()


def _rebac_pre_delete(
    sender: type[Model],
    instance: Any,
    using: str,
    origin: Any = None,
    **kwargs: Any,
) -> None:
    from .actors import bypassing
    from .managers import RebacQuerySet, TrackedQuerySet
    from .mixins import RebacMixin, _gate_delete, delete_scope

    scope = delete_scope(origin, using)
    if scope is None:
        # A collection no owner started (the delete of a tracked third-party
        # row, or of a model a value-writing on_delete points at): gated here,
        # before the collector writes (``_gate_unowned_row``).
        covered = not bypassing() and _gate_unowned_row(sender, instance, using, origin)
        if isinstance(instance, RebacMixin) and not covered:
            _gate_delete(sender, instance, scope=None, using=using)
        return
    # Scoped roots were gated by their owner; base-manager roots are explicitly
    # unscoped. Only rows actually covered by that root operation can skip.
    covered = (
        origin is instance
        or instance.pk in scope.covered_pks.get(sender, set())
        or (
            isinstance(origin, (RebacQuerySet, TrackedQuerySet))
            and origin.model is sender
            and instance.pk in scope.root_pks
        )
    )
    if isinstance(instance, RebacMixin) and not covered:
        _gate_delete(
            sender,
            instance,
            scope=(scope.actor, scope.unscoped or not scope.checks_delete),
            using=using,
        )


@dataclass(frozen=True)
class _UnownedDelete:
    """A delete no owner started, as gated at the first row Django signals."""

    origin: Any
    policy: GatePolicy | None
    # The rows whose removal and dependants the batch gated, and the resource
    # rows whose ``delete`` it checked, as ``(model, pk)``.
    gated: frozenset[tuple[type[Model], Any]]
    authorized: frozenset[tuple[type[Model], Any]]


# Keyed, weakly, by the atomic block ``Collector.delete()`` opens around its
# signals and writes (the connection's innermost block while a receiver runs),
# so an entry goes with its delete, refused or done.
_unowned_deletes: ContextVar[WeakKeyDictionary[Any, _UnownedDelete] | None] = ContextVar(
    "rebac_unowned_deletes", default=None
)


def _gate_unowned_row(sender: type[Model], instance: Model, using: str, origin: Any) -> bool:
    """Gate a row of a delete no owner started; return whether its ``delete`` was checked.

    Django sends ``pre_delete`` for every collected row inside the
    transaction ``Collector.delete()`` opens, before it writes anything. The
    first row re-collects the delete from its origin, as Django collected it,
    and gates that collection as one batch under the ambient actor
    (``_gate_unowned_collection``); every later row of the same delete is
    found in it. A row the batch does not hold is gated on its own: every row
    of a delete with no origin, and a row Django collected that no longer
    depended on the root when the batch collected again.
    """
    collection = None
    blocks = connections[using].atomic_blocks
    if isinstance(origin, (Model, models.QuerySet)) and blocks:
        kept = _unowned_deletes.get()
        if kept is None:
            kept = WeakKeyDictionary()
            _unowned_deletes.set(kept)
        collection = kept.get(blocks[-1])
        if collection is None or collection.origin is not origin:
            collection = kept[blocks[-1]] = _gate_unowned_collection(origin, using)
    key = (sender, instance.pk)
    if collection is not None and key in collection.authorized:
        return True
    if collection is None or key not in collection.gated:
        from .watch import gate_policy

        policy = collection.policy if collection is not None else gate_policy(using)
        if policy is not None:
            _gate_unowned_dependants(using, sender, [instance], policy)
            _gate_backed_rows([instance], using=using, deleting=True)
    return False


def _gate_unowned_collection(origin: Any, using: str) -> _UnownedDelete:
    """Gate the collection of a delete no owner started, from its origin.

    The collection is Django's for the origin (the instance, or the queryset
    on the delete's alias), collected as an owned delete is
    (``_GateCollector``), so that it also holds the rows a gate reads that
    Django removes without ``pre_delete``, such as the through rows of a fast
    delete. It applies only ``CASCADE`` and ``DB_CASCADE`` (``updates=False``):
    Django's own collection ran every other handler once, and
    ``_gate_unowned_dependants`` gates what they write. The dependants of
    every collected model are gated first
    (``_gate_unowned_dependants``, which refuses a ``DB_CASCADE`` into rows a
    gate reads); then every collected row is gated as a removal, except the
    edges of resources the same delete removes; then ``delete`` is checked on
    the collected resource rows, one batch per model. A ``RebacMixin`` origin
    instance is left to its own receiver, which gates it alone, with its pin.
    """
    from .actors import resolve
    from .mixins import RebacMixin, authorize_deletes
    from .watch import gate_policy, model_write

    single = isinstance(origin, Model)
    with model_write(model=type(origin) if single else origin.model, using=using):
        policy = gate_policy(using)
        if policy is None:
            return _UnownedDelete(origin, None, frozenset(), frozenset())
        collector = _GateCollector(using, origin, policy, updates=False)
        collector.collect(cast(Any, [origin] if single else origin.using(using)))
        data = {model: list(cast(Iterable[Model], rows)) for model, rows in collector.data.items()}
        removed = _removed_resources(data)
        if isinstance(origin, RebacMixin):
            data[type(origin)] = [row for row in data[type(origin)] if row is not origin]
        ordered = sorted(
            ((model, rows) for model, rows in data.items() if rows),
            key=lambda item: item[0]._meta.label_lower,
        )
        # A refusal of what Django or the database does to dependants comes first.
        for model, rows in ordered:
            _gate_unowned_dependants(using, model, rows, policy)
        for _model, rows in ordered:
            _gate_backed_rows(rows, using=using, deleting=True, exempt=removed)
        actor, unscoped = resolve(mode="ambient", strict=False, subject_label="Cascaded delete")
        covered: dict[type[Model], set[Any]] = {}
        authorize_deletes(data, actor=actor, unscoped=unscoped, using=using, covered=covered)
    return _UnownedDelete(
        origin,
        policy,
        frozenset((model, row.pk) for model, rows in data.items() for row in rows),
        frozenset((model, pk) for model, pks in covered.items() for pk in pks),
    )


def _rebac_cascade_resource(
    sender: type[Model],
    instance: Any,
    using: str = "default",
    origin: Any = None,
    **kwargs: Any,
) -> None:
    from .mixins import delete_scope

    scope = delete_scope(origin, using)
    identities = model_identities(sender, instance)
    if scope is not None:
        scope.identities.update(identities)
        return  # the owner holds the old captures and finishes once for the collection
    else:
        cleanup_identities(identities, using=using)


@receiver(post_delete, sender="rebac.SchemaOverride")
def _rebac_schema_cascade_revision(
    sender: type[Model], *, instance: Any, origin: Any = None, using: str, **_: Any
) -> None:
    """Cover collector cascades whose origin does not own schema publication."""
    from .models.generation import SchemaGeneration
    from .models.schema_write import SchemaQuerySet, SchemaRow, schema_index_write

    if not isinstance(origin, (SchemaRow, SchemaQuerySet)):
        with schema_index_write(using, auditing=instance._audit_decision) as auditing:
            SchemaGeneration.objects.advance(using=using)
            instance._audit_change(created=False, auditing=auditing)


@receiver(pre_delete, sender="rebac.SchemaOverride")
def _rebac_schema_cascade_begin(
    sender: type[Model], *, instance: Any, using: str, origin: Any = None, **_: Any
) -> None:
    from .models.schema_write import SchemaQuerySet, SchemaRow, schema_audit_decision

    if not isinstance(origin, (SchemaRow, SchemaQuerySet)):
        instance._audit_decision = schema_audit_decision(using)
        if instance._audit_decision:
            # The target content type is gone after the delete; name it now.
            instance._audit_target = instance._audit_target_repr()


def _tracked_pre_save(
    sender: type[Model],
    instance: Any,
    using: str,
    raw: bool = False,
    update_fields: Iterable[str] | None = None,
    **kwargs: Any,
) -> None:
    if not raw:
        _gate_backed_field_change(sender, instance, using, update_fields)


def _tracked_m2m(
    sender: type[Model],
    instance: Any,
    action: str,
    reverse: bool,
    model: type[Model],
    pk_set: set[Any] | None,
    using: str,
    **kwargs: Any,
) -> None:
    if sender not in _throughs:
        return
    if action in {"pre_add", "pre_remove", "pre_clear"}:
        pre_gated = _related_m2m_write.get()
        if pre_gated is None or not pre_gated.covers(sender, instance, reverse, pk_set, using):
            _gate_m2m(sender, instance, reverse, model, pk_set, using)


def _gate_m2m(
    sender: type[Model],
    instance: Any,
    reverse: bool,
    model: type[Model],
    pk_set: set[Any] | None,
    using: str,
) -> set[tuple[Any, Any]]:
    """Gate each resource endpoint owning an affected M2M-backed edge.

    Returns the through pairs the gate decided on, so the related-manager
    wrapper can exempt exactly those rows from the per-row gates; an early
    return yields no pairs, and the per-row gates then decide for themselves.
    """
    from .actors import enforcing, is_sudo
    from .mixins import RebacMixin
    from .watch import gate_policy

    pinned = getattr(instance, "actor", None)
    if not enforcing() or (
        is_sudo()
        and (not isinstance(instance, RebacMixin) or not callable(pinned) or pinned() is None)
    ):
        return set()
    owner_model = sender._meta.auto_created
    if not isinstance(owner_model, type):
        return set()
    owner_type = model_resource_type(owner_model)
    program = gate_policy(using)
    if program is None:
        return set()
    watched = program.watched.get(sender._meta.label_lower)
    types = {owner_type} if owner_type is not None else set()
    if watched is not None:
        types.update(watched.resource_types)
    types = {type_ for type_ in types if program.gates_edges(type_)}
    if not types or pk_set == set():
        return set()
    actor, bypass = _edge_actor(instance, relation=True)
    if bypass:
        return set()
    # The pairs in the through table's own field order: their source column
    # names the declaring owner, also when the instance is a multi-table child.
    pairs, _ = _through_edges(sender, instance, reverse, pk_set, using)
    _gate_direct_through_rows({sender: pairs}, using, actor=actor, bulk=False)
    return pairs


def _affected_backing_ids(
    program: Any,
    *,
    using: str,
    owner_pks: dict[type[Model], set[Any]],
    resource_types: set[str],
    through: type[Model] | None = None,
    changed_field: models.Field[Any, Any] | None = None,
    proposed: Model | None = None,
    proposed_rows: Sequence[Model] = (),
    written: Iterable[str] | None = None,
    row_pks: dict[type[Model], set[Any]] | None = None,
) -> dict[str, set[str]]:
    """Find source rows reached through a changed hop, including nested paths."""
    from .field_backing import (
        resolve_attribute_backing,
        resolve_const_backing,
        resolve_field_backing,
    )

    resolved_lineages = {
        (lineage.resource_type, lineage.relation.name): lineage
        for values in program.lineages.values()
        for lineage in values
    }
    affected: dict[str, set[str]] = {}
    for definition in program.schema.definitions:
        type_ = definition.resource_type
        if type_ not in resource_types:
            continue
        for relation in definition.relations:
            lineage = resolved_lineages.get((type_, relation.name))
            if lineage is not None:
                if through is None and changed_field is not None:
                    ids = _lineage_affected_ids(
                        lineage,
                        using=using,
                        owner_pks=owner_pks if row_pks is None else row_pks,
                        written=written,
                        changed_field=changed_field,
                        proposed_rows=(*proposed_rows, *([proposed] if proposed else [])),
                    )
                    if ids:
                        affected.setdefault(type_, set()).update(ids)
                continue
            arms = resolve_field_backing(definition, relation)
            # Arms share their source and filters. Inspect each shared column
            # once; affected declaring identities are accumulated in sets.
            backing = arms[0] if arms else None
            attribute = resolve_attribute_backing(definition, relation)
            const = resolve_const_backing(definition, relation)
            if backing is not None:
                source = backing.source_model
                paths = tuple(
                    sorted(
                        {
                            path
                            for arm in arms
                            for path in (
                                arm.path,
                                *arm.filters,
                                *((arm.generic.ct_field,) if arm.generic else ()),
                            )
                        }
                    )
                )
            elif attribute is not None:
                source = attribute.target_model
                paths = (attribute.field.name, *attribute.filters)
            elif const is not None:
                source = const.source_model
                paths = tuple(const.filters)
            else:
                continue
            for prefix in sorted(
                _changed_hop_prefixes(
                    source,
                    paths,
                    owner_pks,
                    through,
                    changed_field,
                )
            ):
                owner = source
                for part in prefix.split("__") if prefix else ():
                    related = owner._meta.get_field(part).related_model
                    assert related is not None
                    owner = related
                concrete = owner._meta.concrete_model
                assert concrete is not None
                pks = owner_pks[concrete]
                lookup = f"{prefix}__pk__in" if prefix else "pk__in"
                for row in source._base_manager.using(using).filter(**{lookup: pks}):
                    resource_id: str | None
                    if backing is not None or const is not None:
                        resource_id = to_object_ref(row).resource_id
                    else:
                        assert attribute is not None
                        value = getattr(row, attribute.field.attname)
                        if attribute.resource is None:
                            resource_id = attribute.container_id_of(value)
                        else:
                            resource_id = attribute.resource if value == attribute.value else None
                    if resource_id is not None:
                        affected.setdefault(type_, set()).add(resource_id)
            if (
                attribute is not None
                and proposed is not None
                and source._meta.concrete_model is proposed._meta.concrete_model
                and changed_field is attribute.field
            ):
                value = getattr(proposed, attribute.field.attname)
                if attribute.resource is None:
                    new_id = attribute.container_id_of(value)
                else:
                    new_id = attribute.resource if value == attribute.value else None
                if new_id is not None:
                    affected.setdefault(type_, set()).add(new_id)
    return affected


# Subtree predicates contain several comparisons per place. Keep OR depth
# below SQLite's expression-depth limit; KEY_CHUNK bounds flat key lists instead.
_LINEAGE_CHUNK = 200


def _lineage_affected_ids(
    lineage: ResolvedLineageBacking,
    *,
    using: str,
    owner_pks: dict[type[Model], set[Any]],
    changed_field: models.Field[Any, Any],
    proposed_rows: Sequence[Model],
    written: Iterable[str] | None = None,
) -> set[str]:
    """The rows whose lineage a write to a path or scope column changes.

    The written rows, and the stored rows whose path starts with a written
    row's stored path (in its stored scope) or its proposed path (in its
    proposed scope): what a row at either path reaches.
    """
    model = lineage.model
    concrete = model._meta.concrete_model
    assert concrete is not None
    columns = lineage.columns()
    if changed_field.model._meta.concrete_model is not model._meta.concrete_model or not any(
        changed_field is column for column in columns
    ):
        return set()
    rows = model._base_manager.using(using)
    # A multi-table child's row is its ancestor's row: read the ancestor's key
    # through the child, whatever the child names its own key.
    pks: set[Any] = set()
    for owner, keys in owner_pks.items():
        if owner is concrete:
            pks |= keys
        elif keys and issubclass(owner, concrete):
            pks.update(
                owner._base_manager.using(using)
                .filter(pk__in=keys)
                .values_list(concrete._meta.pk.attname, flat=True)
            )
    names = [lineage.path.attname, *(field.attname for field in lineage.scope)]
    stored_places = {row["pk"]: row for row in rows.filter(pk__in=pks).values("pk", *names)}
    places = {tuple(row[name] for name in names) for row in stored_places.values()}
    assigned = (
        None
        if written is None
        else {field.attname for field in columns if {field.name, field.attname} & set(written)}
    )
    for row in proposed_rows:
        if not isinstance(row, concrete):
            continue
        pk = getattr(row, concrete._meta.pk.attname)
        stored = stored_places.get(pk)
        place = tuple(
            getattr(row, name)
            if row._state.adding or stored is None or assigned is None or name in assigned
            else stored[name]
            for name in names
        )
        if not any(callable(getattr(value, "resolve_expression", None)) for value in place):
            places.add(place)
    # Canonical prefixes are ordered before their descendants. One minimal
    # ancestor covers every longer place in the same scope, old or proposed.
    minimal: dict[tuple[Any, ...], str] = {}
    reaches = []
    for place in sorted(places, key=lambda place: (repr(place[1:]), place[0] or "")):
        path, scope = place[0], place[1:]
        if not path or (scope in minimal and path.startswith(minimal[scope])):
            continue
        minimal[scope] = path
        reaches.append(lineage.subtree(path, dict(zip(names, place, strict=True))))
    codec = identity_codec(model, lineage.identity)
    found: set[str] = set()
    selections = [Q(pk__in=pks)] if pks else []
    for start in range(0, len(reaches), _LINEAGE_CHUNK):
        part = Q()
        for reach in reaches[start : start + _LINEAGE_CHUNK]:
            part |= reach
        selections.append(part)
    for selection in selections:
        for value in rows.filter(selection).order_by().values_list(lineage.identity, flat=True):
            if value is not None:
                found.add(codec.wire(value, using=using))
    return found


def _changed_hop_prefixes(
    source: type[Model],
    paths: Iterable[str],
    owner_pks: dict[type[Model], set[Any]],
    through: type[Model] | None,
    changed_field: models.Field[Any, Any] | None,
) -> set[str]:
    from .field_backing import _relation_path

    prefixes: set[str] = set()

    def visit(owner: type[Model], field: Any, prefix: str) -> None:
        if owner._meta.concrete_model not in owner_pks:
            return
        if through is not None:
            hop_through = getattr(getattr(field, "remote_field", None), "through", None)
            hop_through = hop_through or getattr(field, "through", None)
            matches = (
                isinstance(hop_through, type)
                and issubclass(hop_through, models.Model)
                and hop_through._meta.concrete_model is through._meta.concrete_model
            )
        else:
            matches = field is changed_field or getattr(field, "field", None) is changed_field
        if matches:
            prefixes.add(prefix.rpartition("__")[0])

    for path in paths:
        _relation_path(source, path, lookup=True, visit=visit)
    return prefixes


def _edge_actor(instance: Any, *, relation: bool = False) -> tuple[SubjectRef | None, bool]:
    from .actors import resolve
    from .mixins import RebacMixin

    effective = getattr(instance, "effective_actor", None)
    if isinstance(instance, RebacMixin) and callable(effective) and not relation:
        return cast(tuple[SubjectRef | None, bool], effective(strict=True))
    return resolve(
        pinned_actor=instance.actor() if relation and isinstance(instance, RebacMixin) else None,
        mode="relation" if relation else "ambient",
        strict=True,
        subject_label="Backed relation write",
    )


class BackedEdgeDenied(PermissionDenied):
    """``write`` refused on the declaring resource of a backed edge."""

    def __init__(self, message: str, actor: SubjectRef, resource: ObjectRef) -> None:
        super().__init__(message, actor=actor, action="write", resource=resource)


def _unresolved_backed_write(
    row: Model | type[Model], actor: SubjectRef | None
) -> PermissionDenied:
    """The refusal of a bulk write whose value for a watched column the gate cannot read.

    No row is decided: it names the written model's type with the empty id,
    for the statement's actor (the ambient one when the owner pinned none).
    """
    resource_type = model_resource_type(row if isinstance(row, type) else type(row))
    return PermissionDenied(
        "Bulk write cannot resolve a backed field expression; use checked saves or sudo.",
        actor=actor if actor is not None else current_actor(),
        action="write",
        resource=ObjectRef(resource_type, "") if resource_type else None,
    )


def _check_edge_writes(
    actor: SubjectRef | None,
    resource_type: str,
    ids: set[str],
    *,
    using: str,
    bulk: bool = False,
) -> None:
    """``write`` on the rows an edge's change reaches, decided on the alias of the write."""
    from .backends import backend
    from .watch import gate_policy

    assert actor is not None
    program = gate_policy(using)
    if program is not None and not program.has_node(resource_type, "write"):
        # The type has permissions (``GatePolicy.gates_edges``) and none of
        # them decides a write: no actor can be checked, so none is admitted.
        raise BackedEdgeDenied(
            f"{resource_type} declares no write permission, so a write that changes "
            "its backed edges is refused. Declare `permission write`, or write under sudo().",
            actor,
            ObjectRef(resource_type, sorted(ids)[0]),
        )
    active = backend()
    from .backends.local import LocalBackend

    if isinstance(active, LocalBackend):
        from .compile.read import held

        allowed = held(
            backend=active,
            origin="other",
            resource_type=resource_type,
            action="write",
            actor=actor,
            ids=ids,
            using=using,
        )
    else:
        allowed = {
            id_
            for id_ in ids
            if active.check_access(
                subject=actor, action="write", resource=ObjectRef(resource_type, id_)
            ).allowed
        }
    denied = ids - allowed
    if denied:
        resource = ObjectRef(resource_type, sorted(denied)[0])
        if bulk:
            raise BackedEdgeDenied("Bulk write: row outside actor scope.", actor, resource)
        raise BackedEdgeDenied(f"Denied: {actor} cannot write {resource}", actor, resource)


def _gate_backed_rows(
    rows: Iterable[Model],
    *,
    using: str,
    names: Iterable[str] | None = None,
    proposed: dict[str, Any] | None = None,
    projected: dict[Any, dict[str, Any]] | None = None,
    actor: SubjectRef | None = None,
    bypass: bool = False,
    deleting: bool = False,
    exempt: Mapping[str, Collection[str]] = MappingProxyType({}),
) -> None:
    """Batch the backed-edge gate for signal-free queryset writes.

    ``proposed`` is one set of values for every row, ``projected`` the values
    of each row by primary key; a row ``projected`` omits keeps its stored
    values. ``exempt`` names, by type, the resources the same delete removes:
    their own edges go with them and need no ``write``. A row ``deleting``
    removes is gated for the columns of its own table (``_removed_fields``).
    """
    if bypass:
        return
    changed_names = set(names) if names is not None else None
    materialized = list(rows)
    pre_gated = _related_m2m_write.get()
    if pre_gated is not None and materialized and proposed is None and projected is None:
        # The related-manager wrapper checked exactly these pairs as inserts
        # or deletes; rows a consumer handler adds during the call, and any
        # update that would move a gated pair elsewhere, are still gated here.
        materialized = [row for row in materialized if not pre_gated.covers_row(row)]
        if not materialized:
            return
    from .watch import gate_policy, inherited_watch

    program = gate_policy(using)
    if program is None:
        return
    stored: dict[tuple[type[Model], Any], dict[str, Any]] = {}
    model_pks: dict[type[Model], set[Any]] = {}
    for row in materialized:
        if row.pk is not None and not row._state.adding:
            model_pks.setdefault(type(row), set()).add(row.pk)
    for model, pks in model_pks.items():
        if not _current_watch(model, using, changed_names):
            continue
        watch = inherited_watch(program.watched, model)
        if watch is None:
            continue
        columns = sorted(
            {
                field.attname
                for field in (_removed_fields(model) if deleting else model._meta.concrete_fields)
                if {field.name, field.attname} & watch.fields
                and (changed_names is None or {field.name, field.attname} & changed_names)
            }
            - {model._meta.pk.attname}
        )
        if not columns:
            continue
        for values in _stored(model, using).filter(pk__in=pks).values("pk", *columns):
            stored[(model, values["pk"])] = values
    through_pairs: dict[type[Model], set[tuple[Any, Any]]] = {}
    last_row: Model | None = None
    for row in materialized:
        last_row = row
        if row._meta.auto_created:
            _collect_through_pair(row, through_pairs)
        changes = projected.get(row.pk, {}) if projected is not None else proposed
        if changes is not None:
            watch = inherited_watch(program.watched, type(row))
            for field in row._meta.concrete_fields:
                if watch is None or not {field.name, field.attname} & watch.fields:
                    continue
                key = field.name if field.name in changes else field.attname
                if key not in changes:
                    continue
                value = changes[key]
                if callable(getattr(value, "resolve_expression", None)):
                    raise _unresolved_backed_write(row, actor)
                if isinstance(value, Model):
                    setattr(row, field.name, value)
                else:
                    setattr(row, field.attname, value)
            if row._meta.auto_created:
                _collect_through_pair(row, through_pairs)
    candidates = _batched_backed_field_candidates(
        materialized, stored, program, using, changed_names, deleting=deleting
    )
    _gate_direct_through_rows(through_pairs, using, actor=actor, exempt=exempt)
    candidates = {
        type_: remaining
        for type_, ids in candidates.items()
        if program.gates_edges(type_) and (remaining := ids - set(exempt.get(type_, ())))
    }
    if not candidates:
        return
    if actor is None:
        # Tracked querysets have no pinned actor; use their ambient scope.
        assert last_row is not None
        actor, bypass = _edge_actor(last_row)
        if bypass:
            return
    for resource_type, ids in sorted(candidates.items()):
        _check_edge_writes(actor, resource_type, ids, using=using, bulk=True)


def _gate_backed_update(
    rows: models.QuerySet[Any],
    values: dict[str, Any],
    *,
    keys: Sequence[Any],
    actor: SubjectRef | None = None,
    instance: Model | None = None,
    bypass: bool = False,
) -> dict[str, Any]:
    """Gate a queryset update of watched columns; return the values to write.

    ``rows`` is the statement as the caller built it and ``keys`` the primary
    keys its owner selected; the statement writes no other row. Django
    resolves the assignments in an ``UpdateQuery`` of ``rows``, with its
    annotations and its refusal of joined references. A literal value is
    gated on every keyed row, from the row's stored values. An expression
    assigned to a watched column is evaluated by the database: the keyed rows
    are read under a row lock, a ``SELECT`` of ``rows`` computes each row's
    value, and each row is gated with the value computed for it. The returned
    assignment writes exactly that value to that row and leaves any other row
    unchanged, so the ``UPDATE`` writes no value the gate did not decide on.
    """
    from django.db.models.sql.subqueries import UpdateQuery

    from .managers import RebacQuerySet
    from .watch import gate_policy, model_is_watched

    program = gate_policy(rows.db)
    if program is None:
        return values
    query: Any = rows.query.chain(UpdateQuery)
    query.add_update_values(values)
    computed = [
        field
        for update in (query, *query.get_related_updates())
        for field, _, value in update.values
        if callable(getattr(value, "resolve_expression", None))
        and model_is_watched(program.watched, rows.model, (field.attname,))
    ]
    stored = _stored(rows.model, rows.db).filter(pk__in=keys)
    if not computed:
        _gate_backed_rows(
            stored, using=rows.db, names=values, proposed=values, actor=actor, bypass=bypass
        )
        return values
    names = {name for field in computed for name in (field.name, field.attname)}
    given = {name: value for name, value in values.items() if name not in names}
    locked = list(stored)
    selection = (
        rows._system_capture(reason="rebac.write.destinations")
        if isinstance(rows, RebacQuerySet)
        else rows
    )
    aliases = {
        f"_rebac_destination_{index}": values.get(field.name, values.get(field.attname))
        for index, field in enumerate(computed)
    }
    projected = {
        item["pk"]: {
            field.attname: None if item[alias] is None else field.to_python(item[alias])
            for field, alias in zip(computed, aliases, strict=True)
        }
        for item in selection.order_by().annotate(**aliases).values("pk", *aliases)
    }
    _gate_backed_rows(
        locked,
        using=rows.db,
        names=values,
        projected={row.pk: {**given, **projected.get(row.pk, {})} for row in locked},
        actor=actor,
        bypass=bypass,
    )
    if instance is not None:
        for field in computed:
            setattr(instance, field.attname, projected[instance.pk][field.attname])
    # The shape of Django's own bulk_update(), with the stored value as default.
    cast_case = connections[rows.db].features.requires_casted_case_in_updates
    for field in computed:
        case = models.Case(
            *(
                models.When(pk=pk, then=models.Value(assigned[field.attname], output_field=field))
                for pk, assigned in projected.items()
            ),
            default=models.F(field.attname),
            output_field=field,
        )
        given[field.attname] = Cast(case, output_field=field) if cast_case else case
    return given


def _gate_collection(collector: Collector, *, actor: SubjectRef | None, bypass: bool) -> None:
    """Gate a collected delete, before ``pre_delete`` and before any SQL.

    Every collected row is gated as a removal; a resource the same delete
    removes needs no ``write`` for its own edges. A watched ``DB_SET_NULL``
    dependant becomes a collector update, so the ORM nulls the column, gated,
    before the parent row goes; a watched ``DB_SET_DEFAULT`` dependant is
    refused, its value being the database's to compute. Each update of a
    watched column is gated on the rows it selects now and frozen to them:
    Django then writes exactly those rows, by key.
    """
    from .watch import KEY_CHUNK, _columns_changed, gate_policy, model_is_watched

    using = collector.using
    policy = gate_policy(using)
    if policy is None:
        return
    # django-stubs types the collector's row arguments with a protocol that
    # neither a list nor a queryset satisfies for every checker.
    native: Any = collector
    collected = sorted(collector.data.items(), key=lambda item: item[0]._meta.label_lower)
    # Lineage is a data constraint, including on bypassed collector writes.
    # Django's collector can write UpdateQuery directly, bypassing managers.
    removed_keys: dict[type[Model], set[Any]] = {}
    root = (
        type(collector.origin)
        if isinstance(collector.origin, Model)
        else getattr(collector.origin, "model", None)
    )
    for model, instances in collected:
        if instances and model is not root:
            _columns_changed(policy, model, using)
        concrete = model._meta.concrete_model
        assert concrete is not None
        removed_keys.setdefault(concrete, set()).update(row.pk for row in instances)
    for lineages in policy.lineages.values():
        for lineage in lineages:
            concrete = lineage.model._meta.concrete_model
            assert concrete is not None
            keys = removed_keys.get(concrete, set())
            if not keys:
                continue
            operation = lineage.parent.remote_field.on_delete
            if operation not in (
                models.DB_SET_NULL,
                models.DO_NOTHING,
                models.DB_SET_DEFAULT,
                models.DB_CASCADE,
            ):
                continue
            for chunk in batched(sorted(keys), KEY_CHUNK, strict=False):
                selected = (
                    lineage.model._base_manager.using(using)
                    .filter(**{f"{lineage.parent.name}__pk__in": chunk})
                    .values_list("pk", flat=True)
                )
                surviving = sorted(set(selected) - keys)
                if operation is models.DB_SET_NULL:
                    for part in batched(surviving, KEY_CHUNK, strict=False):
                        native.add_field_update(
                            lineage.parent,
                            None,
                            lineage.model._base_manager.using(using).filter(pk__in=part),
                        )
                elif surviving:
                    raise LineageValidationError(
                        {lineage.path.name: "parent: delete would leave an unvalidated lineage"}
                    )
    proposed: dict[tuple[str, str], tuple[ResolvedLineageBacking, dict[Any, Model], set[str]]] = {}
    for (updated, value), batches in list(native.field_updates.items()):
        _columns_changed(policy, updated.model, using, (updated.name,))
        lineages = policy.lineages_for(updated.model, [updated.name])
        if not lineages:
            continue
        # Freeze the same rows the collector will write, including under sudo.
        frozen = [list(batch) for batch in batches]
        for lineage in lineages:
            _, proposals, names = proposed.setdefault(
                (lineage.resource_type, lineage.relation.name), (lineage, {}, set())
            )
            names.add(updated.name)
            for group in frozen:
                for row in group:
                    if row.pk in removed_keys.get(row._meta.concrete_model, set()):
                        continue
                    target = proposals.setdefault(row.pk, row)
                    setattr(
                        target, updated.attname, value.pk if isinstance(value, Model) else value
                    )
        native.field_updates[updated, value] = frozen
    for lineage, proposals, names in proposed.values():
        lineage.validate_written(
            using=using, instances=proposals.values(), written=names, proposed_parents=True
        )
    if bypass:
        return
    removed = _removed_resources(dict(collected))
    for model, instances in collected:
        rows: list[Model] = list(cast(Iterable[Model], instances))
        _gate_backed_rows(rows, using=using, actor=actor, deleting=True, exempt=removed)
        for field in _referencing_keys(model):
            operation = field.remote_field.on_delete
            if operation not in (models.DB_SET_NULL, models.DB_SET_DEFAULT):
                continue
            if not model_is_watched(policy.watched, field.model, (field.name,)):
                continue
            for batch in native.get_del_batches(rows, [field]):
                dependants = native.related_objects(field.model, [field], batch)
                if operation is models.DB_SET_NULL:
                    native.add_field_update(field, None, dependants)
                elif dependants.exists():
                    raise _on_delete_refused(model, field)
    updates = native.field_updates
    for (updated, value), batches in list(updates.items()):
        if not model_is_watched(policy.watched, updated.model, (updated.name,)):
            continue
        if callable(getattr(value, "resolve_expression", None)):
            raise PermissionDenied(
                f"Cannot delete: on_delete of {updated.model.__name__}.{updated.name} assigns "
                "an expression to a column a permission backing reads, and the gate decides "
                "on values. Use a literal value, or delete under sudo()."
            )
        frozen = [list(batch) for batch in batches]
        _gate_backed_rows(
            [row for part in frozen for row in part],
            using=using,
            names=(updated.name,),
            proposed={updated.name: value},
            actor=actor,
        )
        updates[updated, value] = frozen


class _GateCollector(Collector):
    """Django's collector for a delete the write gates decide on.

    Collection is forced where a gate, or the removal of a deleted subject's
    tuples, needs the rows (``collects``): such a model is never
    fast-deleted, and a ``DB_CASCADE`` into it is collected as a ``CASCADE``,
    as Django's forced collection does. Any other model keeps Django's fast
    delete, and a ``DB_CASCADE`` into it is left to the database.

    With ``updates=False`` it collects only the rows the delete removes, for
    a gate to read: every ``on_delete`` other than ``CASCADE`` and
    ``DB_CASCADE`` is given no dependant, so Django calls no ``SET()`` of a
    callable, ``SET_DEFAULT`` or other handler (one marked
    ``lazy_sub_objs``, such as ``SET_NULL``, is called with no rows). Such a
    collector is never used to delete.
    """

    def __init__(
        self, using: str, origin: Any, policy: GatePolicy | None, *, updates: bool = True
    ) -> None:
        super().__init__(using, origin=origin, force_collection=True)
        self.policy = policy
        self.updates = updates
        self._collects: dict[tuple[type[Model], Any], bool] = {}

    def collects(self, model: type[Model], from_field: Any = None) -> bool:
        """Whether the delete collects ``model``'s rows, reached through ``from_field``.

        It does for rows whose tuples it removes, rows a gate decides on or
        whose dependants' database ``on_delete`` a gate decides on
        (``_database_cascade_gated``), and the rows of an automatically
        created through model reached other than from their owner, whose row
        stays and whose ``write`` is asked for the M2M rows it loses.
        """
        key = (model, from_field)
        if key not in self._collects:
            watched = self.policy.watched if self.policy is not None else MappingProxyType({})
            owner = model._meta.auto_created
            self._collects[key] = _database_cascade_gated(model, watched, identities=True) or (
                self.policy is not None
                and isinstance(owner, type)
                and (owner_type := model_resource_type(owner)) is not None
                and self.policy.gates_edges(owner_type)
                and from_field is not _through_source(model)
            )
        return self._collects[key]

    def can_fast_delete(self, objs: Any, from_field: Any = None) -> bool:
        model = objs._meta.model if hasattr(objs, "_meta") else getattr(objs, "model", None)
        if isinstance(model, type) and self.collects(model, from_field):
            return False
        # Django's own answer, as an unforced collection gives it.
        return Collector(self.using, origin=self.origin).can_fast_delete(objs, from_field)

    def related_objects(self, related_model: Any, related_fields: Any, objs: Any) -> Any:
        rows = super().related_objects(related_model, related_fields, objs)
        if not self.updates and any(
            field.remote_field.on_delete not in (models.CASCADE, models.DB_CASCADE)
            for field in related_fields
        ):
            # Django calls a handler not marked ``lazy_sub_objs`` only when
            # dependants exist; SET_NULL and SET(value) record no row.
            return rows.none()
        if all(
            field.remote_field.on_delete is models.DB_CASCADE
            and not self.collects(related_model, field)
            for field in related_fields
        ):
            # Collection is forced for every DB_CASCADE: the rows of one no
            # gate reads are left to the database.
            return rows.none()
        return rows


def _through_source(through: type[Model]) -> models.ForeignKey[Any, Any] | None:
    """The column of an automatically created through model that names its owner row."""
    # The owner model; django-stubs types the option as a bool.
    owner: Any = through._meta.auto_created
    return next(
        (
            field
            for field in through._meta.fields
            if isinstance(field, models.ForeignKey) and field.remote_field.model is owner
        ),
        None,
    )


def _removed_fields(model: type[Model]) -> Sequence[models.Field[Any, Any]]:
    """The columns a delete of ``model``'s rows removes: those of its own table.

    A multi-table parent's columns stay with the parent row that
    ``delete(keep_parents=True)`` keeps; a parent row the delete removes is
    collected, and gated, as a row of its own.
    """
    concrete = model._meta.concrete_model
    assert concrete is not None
    return concrete._meta.local_concrete_fields


def _removed_resources(data: Mapping[type[Model], Iterable[Model]]) -> dict[str, set[str]]:
    """The resources a collected delete removes, by type: their own edges need no ``write``."""
    removed: dict[str, set[str]] = {}
    for model, rows in data.items():
        resource_type = model_resource_type(model)
        if resource_type is not None:
            removed.setdefault(resource_type, set()).update(
                to_object_ref(row).resource_id for row in rows
            )
    return removed


def _gate_unowned_dependants(
    using: str, model: type[Model], rows: list[Model], policy: GatePolicy
) -> None:
    """Gate what a delete no owner collected does to the dependants of ``rows``.

    Django writes these past every owner. A watched column that ``SET_NULL``,
    ``SET_DEFAULT`` of a constant default, ``SET()`` of a value or
    ``DB_SET_NULL`` changes is gated as the update to the value written,
    under the ambient actor. A watched column that ``DB_SET_DEFAULT``,
    ``SET_DEFAULT`` of a callable default, ``SET()`` of a callable or another
    handler changes, and a ``DB_CASCADE`` into rows a gate decides on, are
    refused while such dependants exist: the database, or code Django ran
    while it collected, computes what is written or removed, and no gate sees
    it. ``CASCADE`` rows are collected, and gated as removals.
    """
    from .watch import model_is_watched

    native: Any = Collector(using=using)
    for field in _referencing_keys(model):
        operation = field.remote_field.on_delete
        dependant = field.model
        if operation is models.DB_CASCADE:
            if not _database_cascade_gated(dependant, policy.watched):
                continue
            value: Any = _COMPUTED
        elif operation in _REMOVING_OR_KEEPING:
            continue
        elif not model_is_watched(policy.watched, dependant, (field.name,)):
            continue
        else:
            value = _on_delete_value(field)
        for batch in native.get_del_batches(rows, [field]):
            dependants = native.related_objects(dependant, [field], batch)
            if value is not _COMPUTED:
                _gate_backed_rows(
                    dependants,
                    using=using,
                    names=(field.name,),
                    proposed={field.name: value},
                )
            elif dependants.exists():
                raise _on_delete_refused(model, field)


_COMPUTED = object()


def _on_delete_value(field: models.ForeignKey[Any, Any]) -> Any:
    """The value the ``on_delete`` of ``field`` writes, or ``_COMPUTED``.

    ``SET_NULL`` and ``DB_SET_NULL`` write ``None``, ``SET_DEFAULT`` the
    field's constant default and ``SET()`` its value. ``SET_DEFAULT`` of a
    callable default, ``SET()`` of a callable, any other handler and
    ``DB_SET_DEFAULT`` compute the value they write; no callable is run here.
    """
    operation = field.remote_field.on_delete
    if operation in (models.SET_NULL, models.DB_SET_NULL):
        return None
    if operation is models.SET_DEFAULT:
        return _COMPUTED if field.has_default() and callable(field.default) else field.get_default()
    deconstruct: Any = getattr(operation, "deconstruct", None)
    if deconstruct is not None:
        path, args, _ = deconstruct()
        if path == "django.db.models.SET" and not callable(args[0]):
            return args[0]
    return _COMPUTED


def _database_cascade_gated(
    model: type[Model],
    watched: Mapping[str, WatchSpec],
    *,
    identities: bool = False,
    seen: frozenset[type[Model]] = frozenset(),
) -> bool:
    """Whether removing rows of ``model`` reaches what a gate decides on.

    It does for a resource or watched model, and for one whose dependants'
    database ``on_delete`` changes a watched column (``DB_SET_NULL``,
    ``DB_SET_DEFAULT``) or removes such rows (``DB_CASCADE``). With
    ``identities``, a model whose rows are subjects counts too: the tuples
    that name a deleted subject are removed after the delete.
    """
    from .watch import model_is_watched

    if model in seen:
        return False
    if model_resource_type(model) is not None or model_is_watched(watched, model):
        return True
    if identities and model_can_resolve_subject(model):
        return True
    for field in _referencing_keys(model):
        operation = field.remote_field.on_delete
        if operation in (models.DB_SET_NULL, models.DB_SET_DEFAULT) and model_is_watched(
            watched, field.model, (field.name,)
        ):
            return True
        if operation is models.DB_CASCADE and _database_cascade_gated(
            field.model, watched, identities=identities, seen=seen | {model}
        ):
            return True
    return False


def _referencing_keys(model: type[Model]) -> list[models.ForeignKey[Any, Any]]:
    """The foreign keys whose ``on_delete`` a delete of ``model`` rows applies, as Django finds them."""
    return [cast(Any, related).field for related in get_candidate_relations_to_delete(model._meta)]


def _on_delete_refused(model: type[Model], field: models.ForeignKey[Any, Any]) -> PermissionDenied:
    operation = field.remote_field.on_delete
    if operation is models.DB_CASCADE:
        change, reason = (
            f"the database would apply {operation} to",
            "no gate sees the rows the database removes",
        )
    elif operation is models.DB_SET_DEFAULT:
        change, reason = (
            f"the database would apply {operation} to",
            "the database computes the value it writes",
        )
    else:
        change, reason = "on_delete would change", "its handler computes the value it writes"
    return PermissionDenied(
        f"Cannot delete {model.__name__}: {change} {field.model.__name__}.{field.name} rows "
        f"that a permission gate decides on, and {reason}. Update or delete those rows "
        "through the ORM first, or delete under sudo()."
    )


def _batched_backed_field_candidates(
    rows: list[Model],
    stored: dict[tuple[type[Model], Any], dict[str, Any]],
    program: Any,
    using: str,
    changed_names: set[str] | None,
    *,
    deleting: bool,
) -> dict[str, set[str]]:
    """Resolve each watched FK and reverse source once for a queryset write."""
    from .field_backing import resolve_attribute_backing
    from .watch import inherited_watch

    groups: dict[
        tuple[type[Model], models.Field[Any, Any]],
        tuple[dict[type[Model], set[Any]], set[Any], list[Model], set[str]],
    ] = {}
    for row in rows:
        model = type(row)
        watch = inherited_watch(program.watched, model)
        if watch is None:
            continue
        old_values = stored.get((model, row.pk), {})
        for field in _removed_fields(model) if deleting else model._meta.concrete_fields:
            if changed_names is not None and not {field.name, field.attname} & changed_names:
                continue
            if not {field.name, field.attname} & watch.fields:
                continue
            old = row.pk if field.primary_key else old_values.get(field.attname)
            new = None if deleting else getattr(row, field.attname)
            if old == new and not deleting:
                continue
            concrete = model._meta.concrete_model
            assert concrete is not None
            owner_pks, fk_values, proposed_rows, resource_types = groups.setdefault(
                (model, field), ({}, set(), [], set(watch.resource_types))
            )
            owner_pks.setdefault(concrete, set())
            if row.pk is not None and not row._state.adding:
                owner_pks[concrete].add(row.pk)
            if isinstance(field, (models.ForeignKey, models.OneToOneField)):
                fk_values.update(value for value in (old, new) if value is not None)
            if not deleting:
                proposed_rows.append(row)
    candidates: dict[str, set[str]] = {}
    for (model, field), (owner_pks, fk_values, proposed_rows, resource_types) in groups.items():
        row_pks = {owner: set(keys) for owner, keys in owner_pks.items()}
        if fk_values and isinstance(field, (models.ForeignKey, models.OneToOneField)):
            target_model = field.related_model._meta.concrete_model
            assert target_model is not None
            owner_pks.setdefault(target_model, set()).update(
                field.related_model._base_manager.using(using)
                .filter(**{f"{field.target_field.name}__in": fk_values})
                .values_list("pk", flat=True)
            )
        for type_, ids in _affected_backing_ids(
            program,
            using=using,
            owner_pks=owner_pks,
            changed_field=field,
            resource_types=resource_types,
            proposed_rows=proposed_rows,
            written=changed_names,
            row_pks=row_pks,
        ).items():
            candidates.setdefault(type_, set()).update(ids)
        for definition in program.schema.definitions:
            if definition.resource_type not in resource_types:
                continue
            for relation in definition.relations:
                attribute = resolve_attribute_backing(definition, relation)
                if (
                    attribute is None
                    or attribute.field is not field
                    or attribute.target_model._meta.concrete_model is not model._meta.concrete_model
                ):
                    continue
                for row in proposed_rows:
                    value = getattr(row, field.attname)
                    new_id = (
                        attribute.container_id_of(value)
                        if attribute.resource is None
                        else attribute.resource
                        if value == attribute.value
                        else None
                    )
                    if new_id is not None:
                        candidates.setdefault(definition.resource_type, set()).add(new_id)
    return candidates


def _collect_through_pair(row: Model, pairs: dict[type[Model], set[tuple[Any, Any]]]) -> None:
    owner_model = row._meta.auto_created
    if not isinstance(owner_model, type):
        return
    fields = [field for field in row._meta.fields if isinstance(field, models.ForeignKey)]
    source_field = next(
        (field for field in fields if field.remote_field.model is owner_model), None
    )
    if source_field is None:
        return
    target_field = next(field for field in fields if field is not source_field)
    source_pk = getattr(row, source_field.attname)
    target_pk = getattr(row, target_field.attname)
    if source_pk is None or target_pk is None:
        return
    pairs.setdefault(type(row), set()).add((source_pk, target_pk))


def _gate_direct_through_rows(
    pairs: dict[type[Model], set[tuple[Any, Any]]],
    using: str,
    *,
    actor: SubjectRef | None = None,
    bulk: bool = True,
    exempt: Mapping[str, Collection[str]] = MappingProxyType({}),
) -> None:
    """``write`` on the owner row and every declaring resource a through pair reaches.

    The pairs are ``(source, target)`` in the through table's field order, so
    the owner is the row the source column names, the declaring parent of a
    multi-table child included. Without ``actor`` the source row's carrying
    actor, else the ambient one, decides.
    """
    from .resources import model_for_resource_type
    from .watch import gate_policy

    program = gate_policy(using)
    if program is None:
        return
    for through, changed in pairs.items():
        owner_model = through._meta.auto_created
        if not isinstance(owner_model, type):
            continue
        fields = [field for field in through._meta.fields if isinstance(field, models.ForeignKey)]
        source_field = next(
            (field for field in fields if field.remote_field.model is owner_model), None
        )
        if source_field is None:
            continue
        target_field = next(field for field in fields if field is not source_field)
        owner_type = model_resource_type(owner_model)
        watched = program.watched.get(through._meta.label_lower)
        types = {owner_type} if owner_type is not None else set()
        if watched is not None:
            types.update(watched.resource_types)
        types = {type_ for type_ in types if program.gates_edges(type_)}
        if not types:
            continue
        source_ids = {source_pk for source_pk, _ in changed}
        target_ids = {target_pk for _, target_pk in changed}
        sources = list(owner_model._base_manager.using(using).filter(pk__in=source_ids))
        if not sources:
            continue
        resolved_actor, bypass = (
            (actor, False) if actor is not None else _edge_actor(sources[0], relation=True)
        )
        if bypass:
            continue
        target_model = target_field.remote_field.model
        source_concrete = owner_model._meta.concrete_model
        target_concrete = target_model._meta.concrete_model
        assert source_concrete is not None and target_concrete is not None
        owner_pks: dict[type[Model], set[Any]] = {source_concrete: {row.pk for row in sources}}
        owner_pks.setdefault(target_concrete, set()).update(target_ids)
        backing_ids = _affected_backing_ids(
            program, using=using, owner_pks=owner_pks, through=through, resource_types=types
        )
        for resource_type in sorted(types):
            ids = backing_ids.get(resource_type, set())
            resource_model = model_for_resource_type(resource_type)
            if resource_model is not None:
                concrete = resource_model._meta.concrete_model
                if concrete is source_concrete:
                    ids.update(to_object_ref(row).resource_id for row in sources)
                if concrete is target_concrete:
                    ids.update(
                        to_object_ref(row).resource_id
                        for row in resource_model._base_manager.using(using).filter(
                            pk__in=target_ids
                        )
                    )
            ids -= set(exempt.get(resource_type, ()))
            if ids:
                _check_edge_writes(resolved_actor, resource_type, ids, using=using, bulk=bulk)


def _gate_backed_field_change(
    sender: type[Model],
    instance: Any,
    using: str,
    update_fields: Iterable[str] | None,
    *,
    deleting: bool = False,
) -> None:
    """Check old and new owners when a watched backing column changes."""
    from .watch import gate_policy

    program = gate_policy(using)
    if not deleting and program is not None and not instance._state.adding:
        lineages = program.lineages_for(sender, update_fields)
        written = (
            set(update_fields)
            if update_fields is not None
            else {
                field.attname
                for field in sender._meta.concrete_fields
                if field.attname not in instance.get_deferred_fields() and not field.primary_key
            }
        )
        if lineages and any(
            {field.name, field.attname} & written
            and callable(getattr(getattr(instance, field.attname), "resolve_expression", None))
            for lineage in lineages
            for field in lineage.columns()
        ):
            values = {
                field.attname: getattr(instance, field.attname)
                for field in sender._meta.concrete_fields
                if {field.name, field.attname} & written and not field.primary_key
            }
            actor, bypass = _edge_actor(instance)
            _gate_backed_update(
                sender._base_manager.using(using).filter(pk=instance.pk),
                values,
                keys=[instance.pk],
                actor=actor,
                instance=instance,
                bypass=bypass,
            )
            return
    candidates = _backed_field_change_candidates(
        sender, instance, using, update_fields, deleting=deleting
    )
    if not candidates:
        return
    program = gate_policy(using)
    if program is None:
        return
    candidates = {type_: ids for type_, ids in candidates.items() if program.gates_edges(type_)}
    if not candidates:
        return
    actor, bypass = _edge_actor(instance)
    if bypass:
        return
    for resource_type, ids in sorted(candidates.items()):
        _check_edge_writes(actor, resource_type, ids, using=using)


def _backed_field_change_candidates(
    sender: type[Model],
    instance: Any,
    using: str,
    update_fields: Iterable[str] | None,
    *,
    deleting: bool = False,
    stored: dict[str, Any] | None = None,
) -> dict[str, set[str]]:
    from .watch import gate_policy, inherited_watch

    if not _current_watch(sender, using, update_fields):
        return {}
    program = gate_policy(using)
    if program is None:
        return {}
    watch = inherited_watch(program.watched, sender)
    if watch is None:
        return {}
    candidates: dict[str, set[str]] = {}
    changed_names = set(update_fields) if update_fields is not None else None
    for field in sender._meta.concrete_fields:
        if changed_names is not None and not {field.name, field.attname} & changed_names:
            continue
        if not {field.name, field.attname} & watch.fields:
            continue
        old = (
            stored.get(field.attname)
            if stored is not None
            else (
                _stored(sender, using)
                .filter(pk=instance.pk)
                .values_list(field.attname, flat=True)
                .first()
                if not instance._state.adding
                else None
            )
        )
        new = None if deleting else getattr(instance, field.attname)
        if old == new:
            continue
        sender_model = sender._meta.concrete_model
        assert sender_model is not None
        owner_pks: dict[type[Model], set[Any]] = {
            sender_model: {instance.pk} if instance.pk is not None else set(),
        }
        row_pks = {owner: set(keys) for owner, keys in owner_pks.items()}
        if isinstance(field, (models.ForeignKey, models.OneToOneField)):
            values = {value for value in (old, new) if value is not None}
            target_model = field.related_model._meta.concrete_model
            assert target_model is not None
            owner_pks.setdefault(target_model, set()).update(
                field.related_model._base_manager.using(using)
                .filter(**{f"{field.target_field.name}__in": values})
                .values_list("pk", flat=True)
            )
        for type_, ids in _affected_backing_ids(
            program,
            using=using,
            owner_pks=owner_pks,
            changed_field=field,
            proposed=None if deleting else instance,
            resource_types=set(watch.resource_types),
            written=update_fields,
            row_pks=row_pks,
        ).items():
            candidates.setdefault(type_, set()).update(ids)
    return candidates


def _mark_schema_caches_stale() -> None:
    from .backends.local import mark_db_loaded_schemas_stale

    mark_db_loaded_schemas_stale()
