"""RebacMixin — model-layer enforcement entry point.

`Meta.rebac_resource_type` is recognised via a custom metaclass that pops the
attribute before delegating to Django's `ModelBase` (which would otherwise
reject it as an unknown Meta option). The value is stored as
`<Model>._meta.rebac_resource_type` after class creation, so callers continue
to read it as a Meta attribute even though Django itself doesn't track it.

Non-model classes (views, menus) use `RebacObjectMeta` instead, which stores
the same keys directly on the class as ``_rebac_resource_type`` etc. rather
than on ``_meta``. ``RebacModelBase`` inherits ``RebacObjectMeta`` and only
overrides where the captured values land.
"""

from __future__ import annotations

import copy
import datetime
import decimal
import json
import pickle
import uuid
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from functools import cache
from typing import TYPE_CHECKING, Any, ClassVar, Self, cast

from django.core.exceptions import (
    FieldDoesNotExist,
    ImproperlyConfigured,
    ObjectDoesNotExist,
    ValidationError,
)
from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from django.db import models, router, transaction
from django.db.models.base import ModelBase
from django.db.models.options import DEFAULT_NAMES

from ._id import resource_id_attr
from .actors import _as_actor_only, _bypass_unaudited, actor_context, system_context
from .conf import app_settings
from .errors import PermissionDenied
from .field_visibility import (
    backend_schema,
    effective_field_deny_mode,
    gated_read_fields,
    redacted_fields,
    runtime_field_deny_mode,
)
from .managers import RebacManager, TrackedManager, TrackedQuerySet, _BypassEntry, _hidden_from
from .preflight import _check_new_model
from .resources import model_resource_type
from .schema.cache import schema_operation
from .schema.walker import field_gated_actions
from .types import CheckResult, Consistency, FieldDenyMode, ObjectRef, SubjectRef

_SAVE_VERDICT = "_rebac_save_verdict"
_SAVE_PENDING = "pending"
# The types of loaded values that nothing changes in place: the loaded-value
# snapshot keeps them as they are. Any other value is frozen (``from_db``).
_UNCHANGEABLE = frozenset(
    {
        type(None),
        bool,
        int,
        float,
        str,
        bytes,
        decimal.Decimal,
        datetime.datetime,
        datetime.date,
        datetime.time,
        datetime.timedelta,
        uuid.UUID,
    }
)


def _json_text(value: Any, encoder: Any) -> str:
    """``value`` as a JSON column stores it, whatever the order of its keys."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), cls=encoder)


class _Frozen:
    """A loaded value that can change in place, as its pickle.

    The instance holds the loaded object itself, so a snapshot that shared it
    would change with it. Equal to a current value that is still what was
    loaded: the pickles are compared first, and where they differ (a mapping
    rebuilt in another order pickles differently) the values are. A JSON
    column's are compared as the text it stores, so that ``True`` and ``1``,
    equal in Python and different in the column, count as a change.
    """

    __slots__ = ("encoder", "json", "pickled")

    def __init__(self, pickled: bytes, *, json: bool, encoder: Any) -> None:
        self.pickled = pickled
        self.json = json
        self.encoder = encoder

    def __eq__(self, current: object) -> bool:
        try:
            if pickle.dumps(current, pickle.HIGHEST_PROTOCOL) == self.pickled:
                return True
            loaded = pickle.loads(self.pickled)
            if self.json:
                return _json_text(loaded, self.encoder) == _json_text(current, self.encoder)
            return _same(loaded, current)
        except Exception:
            # What cannot be compared is not shown to be unchanged.
            return False

    def __ne__(self, current: object) -> bool:
        return not self.__eq__(current)

    __hash__ = None  # type: ignore[assignment]


def _same(loaded: Any, current: Any) -> bool:
    """Whether two values whose pickles differ are the same value to a column.

    Plain mappings, lists, tuples and sets are compared member by member and
    type by type: ``1``, ``True`` and ``1.0`` are equal in Python and stored
    differently, as are ``0.0`` and ``-0.0``, ``Decimal("1.0")`` and
    ``Decimal("1.00")``. A mapping's keys are told apart the same way, and
    their order is not a difference. Any other value is compared as its own
    type compares it.
    """
    kind = type(loaded)
    if kind is not type(current):
        return False
    if kind is dict:
        if len(loaded) != len(current):
            return False
        kinds = {key: type(key) for key in current}
        return all(
            kinds.get(key) is type(key) and _same(value, current[key])
            for key, value in loaded.items()
        )
    if kind in (list, tuple):
        return len(loaded) == len(current) and all(map(_same, loaded, current, strict=True))
    if kind in (set, frozenset):
        return {(type(member), member) for member in loaded} == {
            (type(member), member) for member in current
        }
    if kind is float:
        return repr(loaded) == repr(current)
    if kind is decimal.Decimal:
        return str(loaded) == str(current)
    return bool(loaded == current)


def _snapshot_covers(sender: type[models.Model], instance: Any, using: str | None) -> bool:
    """Whether the loaded values describe the row a save to ``using`` writes.

    They were read from one database (``_rebac_loaded_from``) and describe the
    row stored there, and the same row on the database that one's writes go
    to: a replica's row saved to its primary, which the snapshot then follows.
    They say nothing of the row another database stores under the same key,
    wherever the instance has been saved since: ``_state.db`` follows the
    last save or refresh, the snapshot does not.
    """
    if using is None:
        return True
    origin = getattr(instance, "_rebac_loaded_from", None)
    if origin is None:
        return False
    if using == origin:
        return True
    if instance._state.db == origin and using == router.db_for_write(sender, instance=instance):
        instance._rebac_loaded_from = using
        return True
    return False


class _Unknown:
    """A loaded value that could not be kept: equal to nothing, so its field counts as changed."""

    __slots__ = ()

    def __eq__(self, current: object) -> bool:
        return False

    def __ne__(self, current: object) -> bool:
        return True

    __hash__ = None  # type: ignore[assignment]


_UNKNOWN = _Unknown()


@cache
def _json_columns(model: type[models.Model]) -> dict[str, Any]:
    """The attribute names of ``model``'s JSON columns, with each one's encoder."""
    return {
        field.attname: field.encoder
        for field in model._meta.concrete_fields
        if isinstance(field, models.JSONField)
    }


def _identity_field(model: type[models.Model]) -> models.Field[Any, Any] | None:
    """The column ``model``'s rows are identified by, when it is not the primary key."""
    attr = resource_id_attr(model)
    if attr == "pk":
        return None
    for field in model._meta.concrete_fields:
        if attr in (field.name, field.attname):
            return None if field.primary_key else field
    return None


def _loaded_value(value: Any, *, json: bool, encoder: Any) -> Any:
    """``value`` as the loaded-value snapshot keeps it (``RebacMixin.from_db``)."""
    if value is None or (type(value) in _UNCHANGEABLE and not json):
        return value
    if isinstance(value, memoryview):
        return bytes(value)
    if getattr(type(value), "__eq__", None) is object.__eq__:
        # Compared by identity, as ever: a copy would never be equal to it, and
        # a change inside such a value cannot be told from none.
        return value
    try:
        return _Frozen(pickle.dumps(value, pickle.HIGHEST_PROTOCOL), json=json, encoder=encoder)
    except Exception:
        try:
            return copy.deepcopy(value)
        except Exception:
            return _UNKNOWN


REBAC_META_OPTIONS = (
    "rebac_resource_type",
    "rebac_default_action",
    "rebac_subject_relation",
    # Per-model override for the attribute the engine reads when
    # building a resource_id (signals + manager) or a subject_id
    # (``to_subject_ref`` for User / Group). Default resolution order
    # is `Meta.rebac_id_attr` → `app_settings.REBAC_RESOURCE_ID_ATTR`
    # → ``"pk"``. See `_id.resource_id_attr`.
    "rebac_id_attr",
    # The fields shown on a row delivered to a reader of a row that refers to
    # it (``rebac.display``, proposal 0020). Read only under REBAC_DISPLAY_FIELDS.
    "rebac_display_fields",
)


def _capture_rebac_meta(attrs: dict[str, Any]) -> dict[str, Any]:
    """Pop recognised REBAC keys off ``class Meta:`` and return them.

    Called before ``super().__new__()`` so neither Django's ``ModelBase``
    nor plain ``type`` ever sees the keys.

    Only keys defined directly on this ``Meta`` (i.e. in ``vars(meta)``) are
    deleted; inherited keys are captured by value but left intact on the
    ancestor class. Otherwise a subclass that reuses a parent's ``Meta``
    (legitimate for ``RebacObjectMeta`` views/menus) would mutate the
    ancestor in place — its second instantiation would silently lose the
    attributes the metaclass relies on.
    """
    meta = attrs.get("Meta")
    captured: dict[str, Any] = {}
    if meta is None:
        return captured
    own = vars(meta)
    for key in REBAC_META_OPTIONS:
        if key in own:
            captured[key] = own[key]
            delattr(meta, key)
        elif hasattr(meta, key):
            captured[key] = getattr(meta, key)
    return captured


INJECTED_BASE_MANAGER = "_rebac_base"


def _declared_base_manager(meta: Any, bases: tuple[type, ...]) -> str | None:
    """The base manager a model declares, in its own ``Meta`` or through a parent model.

    Django's fallback (``Options.base_manager``) reads only the first parent
    model. Every parent is read here, in order, so listing a library mixin
    first cannot discard a base manager declared by a later parent. The
    injected manager and Django's automatic one are not declarations. An
    injected name inherited through Meta does not select the fallback; only
    an explicit declaration on this Meta opts back into it.
    """
    name = getattr(meta, "base_manager_name", None)
    if name is not None and (name != INJECTED_BASE_MANAGER or "base_manager_name" in vars(meta)):
        return None if name == INJECTED_BASE_MANAGER else str(name)
    for base in bases:
        if hasattr(base, "_meta"):
            inherited = cast(Any, base)._base_manager.name
            if inherited not in ("_base_manager", INJECTED_BASE_MANAGER):
                return str(inherited)
    return None


class RebacObjectMeta(type):
    """Registration metaclass for non-model REBAC resources (views, menus, etc.).

    Captures the same :data:`REBAC_META_OPTIONS` keys as ``RebacModelBase`` but
    stores them directly on the class as ``_rebac_<key>`` attributes rather
    than on ``._meta`` (which only exists on Django models).

    Usage::

        class FileListView(ListView):
            class Meta:
                rebac_resource_type = "app/view"
                rebac_id_attr = "_view_meta.source.operation"

        # After class creation:
        # FileListView._rebac_resource_type == "app/view"
    """

    # Declared so static analysis knows classes built with this metaclass
    # carry these attributes (injected by ``_store_rebac_meta`` at class
    # creation). ``_rebac_resource_type`` is always set (``None`` when no
    # ``Meta.rebac_resource_type`` was given); the other two only appear
    # when their Meta keys were supplied, hence the ``ClassVar`` typing
    # mirrors the runtime "attribute may be absent" contract loosely.
    _rebac_resource_type: str | None
    _rebac_id_attr: str
    _rebac_default_action: str
    # Captured for parity with the model metaclass; only Django models act as
    # subjects, so ``to_subject_ref`` never reads it here (proposal 0006).
    _rebac_subject_relation: str

    def __new__(
        mcs,
        name: str,
        bases: tuple[type, ...],
        attrs: dict[str, Any],
        **kwargs: Any,
    ) -> type:
        captured = _capture_rebac_meta(attrs)
        mcs._carry_rebac_meta(attrs, captured)
        new_cls = super().__new__(mcs, name, bases, attrs, **kwargs)
        mcs._store_rebac_meta(new_cls, captured)
        return new_cls

    @staticmethod
    def _carry_rebac_meta(attrs: dict[str, Any], captured: dict[str, Any]) -> None:
        """Hand the captured options to the class while it is being built."""

    @staticmethod
    def _store_rebac_meta(target_cls: type, captured: dict[str, Any]) -> None:
        # Keys are already named "rebac_*", so prefix with "_" only:
        # "rebac_resource_type" → "_rebac_resource_type"
        for key, value in captured.items():
            setattr(target_cls, f"_{key}", value)


class RebacModelBase(RebacObjectMeta, ModelBase):
    """Custom metaclass that strips ZED-specific Meta attrs before Django sees them.

    Inherits ``RebacObjectMeta`` for the capture logic and overrides
    ``_carry_rebac_meta`` to stash values onto ``._meta`` so callers can still
    read them as ``<Model>._meta.rebac_resource_type`` (signals, manager,
    resources.py), ``class_prepared`` receivers included.

    MRO: RebacModelBase → RebacObjectMeta → ModelBase → type.
    ``super().__new__()`` in ``RebacObjectMeta`` chains through
    ``ModelBase.__new__()`` correctly.
    """

    def __new__(
        mcs, name: str, bases: tuple[type, ...], attrs: dict[str, Any], **kwargs: Any
    ) -> type:
        meta = attrs.get("Meta")
        options: dict[str, Any] = {}
        if meta is None:
            # Django gives a class with no Meta the one its bases expose. The Meta built
            # below would hide it, so its Django options are carried over; rebac_* options
            # are per model and travel only through a Meta the class writes itself.
            inherited = next(
                (cast(Any, base).Meta for base in bases if hasattr(base, "Meta")), None
            )
            options = {
                option: getattr(inherited, option)
                for option in DEFAULT_NAMES
                if option != "abstract" and hasattr(inherited, option)
            }
        base_manager_name = _declared_base_manager(meta, bases)
        if base_manager_name is None:
            base_manager_name = INJECTED_BASE_MANAGER
            attrs[INJECTED_BASE_MANAGER] = TrackedManager()
        options["base_manager_name"] = base_manager_name
        options["default_manager_name"] = getattr(
            meta, "default_manager_name", options.get("default_manager_name", "objects")
        )
        attrs["Meta"] = type("Meta", (meta,) if meta is not None else (), options)
        new_cls = cast(type[models.Model], super().__new__(mcs, name, bases, attrs, **kwargs))
        if not new_cls._meta.abstract:
            queryset_class = getattr(new_cls._meta.base_manager, "_queryset_class", None)
            if not (
                isinstance(queryset_class, type) and issubclass(queryset_class, TrackedQuerySet)
            ):
                raise ImproperlyConfigured(
                    f"{new_cls._meta.label} declares the base manager {base_manager_name!r}, "
                    "whose queryset is not a rebac.TrackedQuerySet. Writes through a model's "
                    "base manager must be gated: build the manager with "
                    "models.Manager.from_queryset() over a TrackedQuerySet subclass that "
                    "applies no actor scope and filters no rows."
                )
            from .signals import connect_owned_model

            connect_owned_model(new_cls)
        return new_cls

    @staticmethod
    def _carry_rebac_meta(attrs: dict[str, Any], captured: dict[str, Any]) -> None:
        attrs["_rebac_options"] = _CapturedOptions(captured)

    @staticmethod
    def _store_rebac_meta(target_cls: type[models.Model], captured: dict[str, Any]) -> None:
        """Nothing to store: ``_CapturedOptions`` put them on ``_meta`` already."""


class _CapturedOptions:
    """Puts the captured ``rebac_*`` options on ``_meta`` as Django builds the class.

    Django adds an attribute that has ``contribute_to_class`` after ``_meta``
    exists and before it sends ``class_prepared``, so a receiver of that
    signal reads the options like any other caller.
    """

    def __init__(self, captured: dict[str, Any]) -> None:
        self.captured = captured

    def contribute_to_class(self, cls: type[models.Model], name: str) -> None:
        for key, value in self.captured.items():
            setattr(cls._meta, key, value)


@dataclass
class DeleteScope:
    origin: Any
    using: str
    actor: SubjectRef | None
    unscoped: bool
    # False for a resource model's base manager: Django's infrastructure path
    # deletes without the ``delete`` check; the backed-edge gate still applies.
    checks_delete: bool = True
    identities: set[ObjectRef] = dataclass_field(default_factory=set)
    root_pks: frozenset[Any] = frozenset()
    # The collected rows whose delete was authorized, by model.
    covered_pks: dict[type[models.Model], set[Any]] = dataclass_field(default_factory=dict)


_delete_scopes: ContextVar[tuple[DeleteScope, ...]] = ContextVar("rebac_delete_scopes", default=())
_insert_scope: ContextVar[tuple[Any, SubjectRef | None, bool] | None] = ContextVar(
    "rebac_insert_scope", default=None
)


def delete_scope(origin: Any, using: str) -> DeleteScope | None:
    return next(
        (
            scope
            for scope in reversed(_delete_scopes.get())
            if scope.origin is origin and scope.using == using
        ),
        None,
    )


@contextmanager
def deletion_owner(
    origin: Any,
    using: str,
    actor: SubjectRef | None,
    unscoped: bool,
    *,
    checks_delete: bool = True,
) -> Iterator[None]:
    from .managers import RebacQuerySet
    from .signals import cleanup_identities

    scope = DeleteScope(origin, using, actor, unscoped, checks_delete)
    if isinstance(origin, models.QuerySet):
        roots = (
            origin._system_capture(reason="rebac.delete.roots")
            if isinstance(origin, RebacQuerySet)
            else origin
        )
        scope.root_pks = frozenset(roots.values_list("pk", flat=True))
    token = _delete_scopes.set((*_delete_scopes.get(), scope))
    try:
        yield
        cleanup_identities(scope.identities, using=using, actor=scope.actor)
    finally:
        _delete_scopes.reset(token)


def delete_collected(
    rows: Any, *, origin: Any, using: str, keep_parents: bool = False
) -> tuple[int, dict[str, int]]:
    """Delete as Django does, authorizing each collected resource model as one batch.

    Django's collector gathers the root and its cascade first. Every resource
    model in the collection is then checked for ``delete`` in one batch for the
    owner's actor, before any row is removed; the root rows its owner already
    checked are covered. ``pre_delete`` skips the rows covered here. The
    backed-edge gate decides on the whole collection first, under the same
    actor (``signals._gate_collection``). Collection is forced for the rows a
    gate or the identity cleanup reads (``signals._GateCollector``): their
    ``DB_CASCADE`` dependants are collected rather than removed by the
    database past the gates, and none of them is fast-deleted unseen. Rows no
    gate reads keep Django's fast delete and ``DB_CASCADE``.
    """
    from .signals import _gate_collection, _GateCollector
    from .watch import gate_policy

    scope = delete_scope(origin, using)
    assert scope is not None
    collector = _GateCollector(using, origin, gate_policy(using))
    if isinstance(rows, models.QuerySet):
        cast(Any, rows)._not_support_combined_queries("delete")
        if rows.query.is_sliced:
            raise TypeError("Cannot use 'limit' or 'offset' with delete().")
        if rows.query.distinct_fields:
            raise TypeError("Cannot call delete() after .distinct(*fields).")
        if cast(Any, rows)._fields is not None:
            raise TypeError("Cannot call delete() after .values() or .values_list()")
        del_query = cast(Any, rows)._chain()
        del_query._for_write = True
        query = del_query.query
        query.select_for_update = False
        query.select_related = False
        query.clear_ordering(force=True)
        collector.collect(del_query)
    else:
        if not cast(Any, rows)._is_pk_set():
            raise ValueError(
                f"{rows._meta.object_name} object can't be deleted because its "
                f"{rows._meta.pk.attname} attribute is set to None."
            )
        collector.collect(cast(Any, [rows]), keep_parents=keep_parents)
    _gate_collection(collector, actor=scope.actor, bypass=scope.unscoped)
    if isinstance(origin, models.QuerySet):
        scope.covered_pks.setdefault(origin.model, set()).update(scope.root_pks)
    else:
        scope.covered_pks.setdefault(type(origin), set()).add(origin.pk)
    authorize_deletes(
        collector.data,
        actor=scope.actor,
        unscoped=scope.unscoped or not scope.checks_delete,
        using=using,
        covered=scope.covered_pks,
    )
    # The writes Django makes for the collection (an unwatched SET_NULL, a
    # consumer's pre_delete or post_delete receiver) run under the actor that
    # started it, with no ambient sudo() in effect.
    with (
        _as_actor_only(scope.actor)
        if scope.actor is not None and not scope.unscoped
        else nullcontext()
    ):
        result = collector.delete()
    if isinstance(rows, models.QuerySet):
        rows._result_cache = None
    return result


def authorize_deletes(
    data: Mapping[type[models.Model], Iterable[models.Model]],
    *,
    actor: SubjectRef | None,
    unscoped: bool,
    using: str,
    covered: dict[type[models.Model], set[Any]],
) -> None:
    """``delete`` on every collected resource row ``covered`` lacks, one check per model.

    The rows are added to ``covered`` once checked, or unchecked when
    ``unscoped``. Without an actor, a row to check raises
    ``MissingActorError``.
    """
    from .backends import backend
    from .errors import MissingActorError

    for model, instances in sorted(data.items(), key=lambda item: item[0]._meta.label_lower):
        resource_type = model_resource_type(model)
        if not issubclass(model, RebacMixin) or resource_type is None:
            continue
        done = covered.setdefault(model, set())
        candidates = [instance for instance in instances if instance.pk not in done]
        if not candidates:
            continue
        if unscoped:
            done.update(instance.pk for instance in candidates)
            continue
        if actor is None:
            raise MissingActorError("Cascaded delete has no actor.")
        identity = resource_id_attr(model)
        identities = {str(getattr(instance, identity)): instance.pk for instance in candidates}
        granted = backend()._held_many(
            origin="other",
            subject=actor,
            actions=("delete",),
            resource_type=resource_type,
            ids=identities,
            using=using,
        )["delete"]
        denied = sorted(set(identities) - granted)
        if denied:
            resource = ObjectRef(resource_type, denied[0])
            raise PermissionDenied(
                f"Denied: {actor} cannot delete {resource}",
                actor=actor,
                action="delete",
                resource=resource,
            )
        done.update(identities.values())


def _next_delete_is_model(instance: models.Model, owner: type[models.Model]) -> bool:
    """Whether the delete after ``owner``'s in the MRO is Django's own.

    Only then does the collector run here; a consumer override keeps its call.
    """
    bases = type(instance).__mro__
    for base in bases[bases.index(owner) + 1 :]:
        if "delete" in base.__dict__:
            return base is models.Model
    return False


@contextmanager
def insertion_scope(instance: Any, actor: SubjectRef | None, unscoped: bool) -> Iterator[None]:
    token = _insert_scope.set((instance, actor, unscoped))
    try:
        yield
    finally:
        _insert_scope.reset(token)


class RebacTrackedMixin(models.Model, metaclass=RebacModelBase):
    """Unscoped write ownership for first-party non-resource backing models."""

    objects: ClassVar[models.Manager[Any]] = TrackedManager()

    class Meta:
        abstract = True

    def save_base(
        self,
        raw: bool = False,
        force_insert: bool | tuple[ModelBase, ...] = False,
        force_update: bool = False,
        using: str | None = None,
        update_fields: Iterable[str] | None = None,
    ) -> None:
        from .audit import audit_denials, save_check
        from .errors import PermissionDenied
        from .watch import gate_policy, model_write

        alias = using or router.db_for_write(type(self), instance=self)
        if raw:
            return super().save_base(raw, force_insert, force_update, alias, update_fields)
        check = save_check.get()
        try:
            with (
                audit_denials(),
                model_write(model=type(self), using=alias, names=update_fields),
            ):
                from .signals import _gate_backed_field_change

                _gate_backed_field_change(type(self), self, alias, update_fields)
                policy = gate_policy(alias)
                lineages = (
                    policy.lineages_for(type(self), update_fields) if policy is not None else ()
                )
                changed_lineages = tuple(
                    lineage
                    for lineage in lineages
                    if lineage.validate_written(
                        using=alias, instances=[self], written=update_fields
                    )
                )
                if check is not None:
                    if check.target is self:
                        # check_save(): the gates passed; Django would write now.
                        raise _SaveChecked
                    check.saved.append((self, self.pk, self._state.adding, self._state.db))
                super().save_base(raw, force_insert, force_update, alias, update_fields)
                for lineage in changed_lineages:
                    lineage.validate_written(
                        [getattr(self, lineage.model._meta.pk.attname)], using=alias
                    )
        except PermissionDenied as exc:
            if check is not None and check.target is self:
                check.denied = exc
            raise

    def check_save(
        self, *, using: str | None = None, update_fields: Iterable[str] | None = None
    ) -> CheckResult:
        """The verdict the save gates reach for ``save()``, without writing.

        ``save()`` itself runs, with these arguments: the model's override,
        Django's preparation (a deferred instance's loaded fields, the key of
        a related object saved after it was assigned, the checks on
        ``update_fields``) and the gates, inside a transaction on the
        instance's write alias that is rolled back.  The instance's first
        save stops where Django would send ``pre_save`` and write.
        ``HAS_PERMISSION`` when it passes the gates (or writes nothing, as
        with empty ``update_fields``), ``NO_PERMISSION`` with the denial's
        reason otherwise, even when an override swallows the denial.

        Nothing is audited inside: the instance's own bypass is taken, and
        audited, before; a bypass taken by anything else is left for the real
        save to audit; no denial is audited.  The instance is left as it was,
        and other model instances the override saves get back their primary
        key and state.  An override's effects outside that transaction run as
        they would in ``save()``.

        The verdict covers the fields the save writes.  Without
        ``update_fields``, ``save()`` leaves the fields redacted when the
        instance was loaded out of the write, even when they were assigned, so
        the check passes without them.  A caller that validates the instance
        after a passing check, with more access than the actor (unique or
        constraint checks under ``system_context``), excludes the fields
        redacted when it loaded (``redacted_fields(instance)``), as
        ``validate_unique()`` does, or the validation answers for values the
        actor can neither read nor write.
        """
        from .audit import SaveCheck, save_check
        from .errors import PermissionDenied

        running = save_check.get()
        if running is not None and running.target is self:
            # Asked again from within its own save(): the running check decides.
            return CheckResult.has(reason="the enclosing check decides")
        if isinstance(self, RebacMixin):
            # The instance's own bypass takes effect with the check, outside
            # the work it rolls back: the save that follows does not audit it.
            self._audit_bypass_once()
        alias = using or router.db_for_write(type(self), instance=self)
        # save() prepares the instance (an override, Django's related keys);
        # the real save prepares it again, so it is left as it was.
        kept = dict(vars(self))
        kept_state = (self._state.adding, self._state.db, dict(self._state.fields_cache))
        # A clean the rehearsed save runs sees a pending decision: it never
        # validates with more access than the actor inside the rehearsal,
        # whichever call is outermost. Restored with the rest of vars().
        vars(self)[_SAVE_VERDICT] = _SAVE_PENDING
        check = SaveCheck(self)
        token = save_check.set(check)
        try:
            with transaction.atomic(using=alias):
                try:
                    self.save(using=using, update_fields=update_fields)
                except _SaveChecked:
                    pass
                transaction.set_rollback(True, using=alias)
        except PermissionDenied as denied:
            return CheckResult.no(reason=str(denied))
        finally:
            save_check.reset(token)
            for instance, pk, adding, db in reversed(check.saved):
                instance.pk = pk
                instance._state.adding = adding
                instance._state.db = db
            vars(self).clear()
            vars(self).update(kept)
            self._state.adding, self._state.db, cache = kept_state
            self._state.fields_cache.clear()
            self._state.fields_cache.update(cache)
        if check.denied is not None:
            return CheckResult.no(reason=str(check.denied))
        return CheckResult.has(reason="the save gates pass")

    def delete(
        self, using: str | None = None, keep_parents: bool = False
    ) -> tuple[int, dict[str, int]]:
        from .actors import resolve
        from .audit import audit_denials
        from .watch import model_write

        alias = using or router.db_for_write(type(self), instance=self)
        if delete_scope(self, alias) is not None:
            if _next_delete_is_model(self, RebacTrackedMixin):
                return delete_collected(self, origin=self, using=alias, keep_parents=keep_parents)
            return super().delete(using=alias, keep_parents=keep_parents)
        actor, unscoped = resolve(mode="ambient", strict=False, subject_label=type(self).__name__)
        with (
            audit_denials(),
            model_write(model=type(self), using=alias),
            deletion_owner(self, alias, actor, unscoped),
        ):
            if _next_delete_is_model(self, RebacTrackedMixin):
                # The collection's gate covers this row too.
                return delete_collected(self, origin=self, using=alias, keep_parents=keep_parents)
            from .signals import _gate_backed_field_change

            _gate_backed_field_change(type(self), self, alias, None, deleting=True)
            return super().delete(using=alias, keep_parents=keep_parents)


class RebacMixin(RebacTrackedMixin):
    """Mix into a model to gate every read / write / delete on REBAC.

    Required: declare `Meta.rebac_resource_type = "<app>/<resource>"`.

    What this installs:
      - `objects = RebacManager()` — replaces the default manager.
      - `_default_manager` points at it; `_base_manager` owns gated writes
        and remains unfiltered for Django's relationship infrastructure.
      - save_base/delete owners gate writes; explicit-sender signals cover cascades.
      - The queryset's materialisation hooks (``_fetch_all()`` and the
        iterators) stamp its actor onto every loaded instance; the actor is
        not visible inside ``from_db()``. ``from_db()`` snapshots loaded
        field values into ``_rebac_loaded_values`` for later dirty-field
        computation (per-field ``write__<f>`` enforcement; see ``mixins.py``).

    Instance-level surface (Odoo PR #179148 triple, plus actor / sudo binding):

      - ``instance.with_actor(actor)`` — pin actor for subsequent
        ``check_access`` / ``has_access`` / ``save()`` / ``delete()`` calls.
        Mirrors the queryset verb; ``as_user`` / ``as_agent`` are sugar
        over it.
      - ``instance.sudo(reason="...")`` — bypass REBAC on this instance only.
        Per CLAUDE.md § 5a the flag is non-transitive: FK / reverse-FK / M2M
        accessors must not inherit it. Native to-one field redaction keeps
        the traversal reader or carrying actor and ignores ``_rebac_sudo_reason``.
        Native reached rows carry no new write/check pin. Rows loaded by a
        sudo/system queryset retain a separate native-read bypass marker;
        other actorless rows use ambient relation scope.
      - ``instance.unsudo()`` — clear only the instance sudo pin, without
        binding an actor.
      - ``instance.is_sudo()`` / ``instance.actor()`` — introspection.
      - ``instance.check_access(action)`` — three-state ``CheckResult``.
      - ``instance.check_candidate(action)`` — check the proposed row as constructed.
      - ``instance.has_access(action)`` — boolean shorthand.
      - ``instance.check_save(using=..., update_fields=...)`` — the verdict
        the save gates reach for ``save()``, without writing.

    Pickle / cross-process posture:
      ``__getstate__`` strips ``_rebac_actor``, traversal-reader and loaded-bypass
      markers, ``_rebac_sudo_reason``, and ``_rebac_loaded_values`` before pickling. Instances crossing
      process / wire boundaries (e.g. ``apply_async(args=[instance])``)
      lose their pinned actor and sudo binding; the receiving worker MUST
      re-attach an actor via middleware / Celery hook before saving. This
      is fail-closed by design — actor identity must be re-asserted at
      every trust boundary, never silently inherited from a serialised
      blob.
    """

    # Django's model metaclass replaces the abstract parent's manager; a
    # concrete model may override ``objects`` with a ``RebacManager``
    # subclass (``RebacManager.from_queryset(...)``). Any other default
    # manager leaves the model unscoped; ``rebac.E024`` reports it.
    objects: ClassVar[RebacManager[Self]] = RebacManager()  # pyright: ignore[reportIncompatibleVariableOverride]

    # Stamped by the queryset's `_fetch_all` / iterators (not `from_db`) so
    # `instance.save()` re-checks against the same actor. Both this and
    # `_rebac_sudo_reason` are stripped by `__getstate__` below — pickled
    # instances arrive at the receiving process with NO actor / NO sudo,
    # forcing the consumer to re-attach via middleware / Celery hook.
    _rebac_actor: SubjectRef | None = None
    _rebac_sudo_reason: str | None = None
    _rebac_bypass_entry: _BypassEntry
    _rebac_field_deny: FieldDenyMode | None = None
    _rebac_resource_id: str | None = None

    if TYPE_CHECKING:
        # Set on the instance by ``from_db`` (never class-level — a
        # class default would survive pickling and defeat the
        # actor-stripping contract in ``__getstate__``). Snapshot of the
        # row's loaded field values, used for per-field dirty detection
        # in save_base.
        _rebac_loaded_values: dict[str, Any]
        # The database that snapshot was read from (``_snapshot_covers``).
        _rebac_loaded_from: str | None

    class Meta(RebacTrackedMixin.Meta):
        abstract = True

    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, value)
        state = vars(self)
        unassigned = state.get("_rebac_unassigned_redactions")
        if unassigned:
            field = cast(Any, self._meta)._forward_fields_map.get(name)
            if field is not None and field.name in unassigned:
                # Includes explicit None and FK attname assignments. Root rows
                # never acquire this bookkeeping; their save rule is unchanged.
                state["_rebac_unassigned_redactions"] = unassigned - {field.name}

    def full_clean(
        self,
        exclude: Iterable[str] | None = None,
        validate_unique: bool = True,
        validate_constraints: bool = True,
    ) -> None:
        """Clean as Django does; uniqueness and constraints share one access decision.

        See :meth:`_rebac_validation_scope`.
        """

        unassigned = self.__dict__.get("_rebac_unassigned_redactions", ())
        if unassigned:
            exclude = set(exclude or ()) | set(unassigned)
        with self._rebac_save_decision():
            super().full_clean(exclude, validate_unique, validate_constraints)

    def validate_unique(self, exclude: Collection[str] | None = None) -> None:
        """Check field uniqueness against every row once this row's save may proceed.

        See :meth:`_rebac_validation_scope`.
        """

        self._rebac_validation_step("validate_unique", exclude, super().validate_unique)

    def validate_constraints(self, exclude: Collection[str] | None = None) -> None:
        """Check model constraints against every row once this row's save may proceed.

        See :meth:`_rebac_validation_scope`.
        """

        self._rebac_validation_step("validate_constraints", exclude, self._rebac_constraints)

    def _rebac_constraints(self, exclude: Collection[str] | None, hidden: frozenset[str]) -> None:
        """Django's ``validate_constraints``, with ``hidden`` left out of cross-row constraints only.

        A ``CheckConstraint`` reads the instance alone, so a field the actor
        may not filter on is no reason to skip it; Django's own loop
        (``Model.validate_constraints``) is kept, with that one difference.
        """

        if not hidden:
            super().validate_constraints(exclude)
            return
        using = router.db_for_write(type(self), instance=self)
        errors: dict[str, list[ValidationError]] = {}
        for model_class, constraints in self.get_constraints():
            for constraint in constraints:
                excluded: set[str] = set(exclude or ())
                if not isinstance(constraint, models.CheckConstraint):
                    excluded |= hidden
                fields: tuple[str, ...] = tuple(getattr(constraint, "fields", ()))
                try:
                    constraint.validate(model_class, self, exclude=excluded, using=using)
                except ValidationError as error:
                    if getattr(error, "code", None) == "unique" and len(fields) == 1:
                        errors.setdefault(fields[0], []).append(error)
                    else:
                        errors = error.update_error_dict(errors)
        if errors:
            raise ValidationError(errors)

    def _rebac_validation_step(
        self,
        step: str,
        exclude: Collection[str] | None,
        run: Callable[..., None],
    ) -> None:
        """Run Django's ``step`` under this row's validation scope.

        A step called on its own (a ``ModelForm`` calls ``validate_unique()``
        and ``validate_constraints()`` directly, after ``full_clean()`` with
        both switched off) owns its save decision exactly as ``full_clean()``
        does, so a consumer ``save()`` that cleans again inside the rehearsal
        sees the pending decision and leaves the cross-row checks to this
        call. The marker is removed when the step established it.
        """

        with self._rebac_save_decision():
            check = self._rebac_validation_scope(step, exclude)
            if check is None:
                return
            scope, unwritten, hidden = check
            excluded = {*(exclude or ()), *unwritten} if unwritten else exclude
            with scope:
                if step == "validate_constraints":
                    self._rebac_constraints(excluded, hidden)
                else:
                    run({*(excluded or ()), *hidden} if hidden else excluded)

    @contextmanager
    def _rebac_save_decision(self) -> Iterator[None]:
        """Own the save decision for a validation call, unless an enclosing call does.

        The marker holds ``None`` until the first cross-row rule asks, then the
        verdict; it is removed on the outermost exit, so nothing survives the
        call (and ``__getstate__`` never pickles it).
        """

        outermost = _SAVE_VERDICT not in vars(self)
        if outermost:
            vars(self)[_SAVE_VERDICT] = None
        try:
            yield
        finally:
            if outermost:
                vars(self).pop(_SAVE_VERDICT, None)

    def _rebac_validation_scope(
        self, step: str, exclude: Collection[str] | None
    ) -> tuple[AbstractContextManager[Any], frozenset[str], frozenset[str]] | None:
        """How Django's ``step`` (``validate_unique`` or ``validate_constraints``) runs, or ``None``.

        A rule that compares this row with other rows reads rows the actor may
        not see. Under an actor it runs with every row visible, in a system
        context attributed to that actor, only when this row's save would pass
        its REBAC gates (:meth:`_rebac_gates_admit`). When the gates refuse, or
        the rehearsal cannot reach them, the step still runs, as the actor
        alone: the rows the actor can read answer, no ambient bypass applies,
        and the fields the filter guard would refuse (the third item, by the
        guard's own rule per model class) are left out of the cross-row rules.
        A refused save therefore learns nothing it could not read, and
        Django's own errors (a duplicate it can see, a ``CheckConstraint``)
        still stand. While a decision is pending (a clean inside the rehearsed
        save) ``None`` skips the step: the enclosing call runs it; any other
        row cleaned inside a rehearsal validates as the actor alone, since a
        bypass entered there could not be audited. For a saved row the step
        leaves out the fields redacted when it loaded (the second item): its
        save leaves them unwritten. The step runs as it is for a model without
        row policy, when none of its rules reads other rows, under a bypass
        that is already in effect, and with no actor (where strict mode
        refuses an actor-less read). An effective bypass includes the
        queryset's unscoped insertion authority and the instance's own
        ``sudo``. It makes every row visible only for this step, sharing the
        bypass's audit entry with the save; the pinned actor outranks an
        ambient bypass, as everywhere.
        """
        from .audit import save_check

        none = frozenset[str]()
        if not model_resource_type(type(self)) or not self._rebac_compares_other_rows(
            step, exclude
        ):
            return nullcontext(), none, none
        running = save_check.get()
        if running is not None and running.target is self:
            return None
        label = f"{self._meta.label_lower}.{step}"
        unwritten = (
            none
            if self._state.adding
            else self.__dict__.get("_rebac_unassigned_redactions", redacted_fields(self))
        )
        actor, unscoped = self.effective_actor()
        if unscoped:
            self._audit_bypass_once()
            return _bypass_unaudited(self._rebac_sudo_reason or label), none, none
        if actor is None:
            # No actor and no bypass: strict mode refuses the read.
            return nullcontext(), none, none
        if running is None:
            verdict = self._rebac_gates_admit()
            if verdict is None:
                return None
            if verdict:
                return self._rebac_elevated(actor, label), unwritten, none
        return _as_actor_only(actor), unwritten, self._rebac_hidden_fields(actor)

    def _rebac_hidden_fields(self, actor: SubjectRef) -> frozenset[str]:
        """The gated fields a filter would be refused on, by the guard's rule, for every model class of this row."""

        if runtime_field_deny_mode(effective_field_deny_mode(self._rebac_field_deny)) == "allow":
            return frozenset()
        hidden: set[str] = set()
        for model in (type(self), *self._meta.get_parent_list()):
            hidden.update(_hidden_from(actor, model, gated_read_fields(model), self._state.db))
        return frozenset(hidden)

    @staticmethod
    @contextmanager
    def _rebac_elevated(actor: SubjectRef, reason: str) -> Iterator[None]:
        """A system context whose audit row names ``actor``, the actor it answers for."""

        with actor_context(actor), system_context(reason=reason):
            yield

    def _rebac_compares_other_rows(self, step: str, exclude: Collection[str] | None) -> bool:
        """Whether Django's ``step`` has a rule that reads rows other than this one.

        Derived from the checks Django itself performs: ``validate_unique``
        runs ``_get_unique_checks`` (unique fields, ``unique_together``,
        ``unique_for_*``), where a primary-key check is only made for a row
        being added with its key set; ``validate_constraints`` validates every
        constraint of the model and its parents, of which a
        ``CheckConstraint`` reads the instance alone.
        """

        excluded = set(exclude or ())
        if step == "validate_constraints":
            # Django hands every constraint ``exclude``; a constraint naming an
            # excluded field validates nothing (constraints.py), and a
            # CheckConstraint reads the instance alone.
            return any(
                not isinstance(constraint, models.CheckConstraint)
                and not (set(getattr(constraint, "fields", ())) & excluded)
                for _model, constraints in self.get_constraints()
                for constraint in constraints
            )
        # Django's own inventory of the checks validate_unique() will run;
        # private, unchanged since 1.x, and not in django-stubs.
        unique_checks, date_checks = cast(Any, self)._get_unique_checks(exclude=excluded)
        # _perform_date_checks skips a check whose date is None.
        if any(
            getattr(self, unique_for) is not None for _m, _lookup, _field, unique_for in date_checks
        ):
            return True
        for model_class, names in unique_checks:
            # Django skips a primary-key check unless the row is being added
            # with its key set, per the model class that owns the check (a
            # multi-table parent's key is not the child's), and skips a check
            # whose values are all None (_perform_unique_checks).
            pk_names = {field.name for field in model_class._meta.pk_fields}
            if set(names) <= pk_names and not (self._state.adding and self.pk is not None):
                continue
            if any(
                getattr(self, model_class._meta.get_field(name).attname, None) is None
                for name in names
            ):
                continue
            return True
        return False

    def _rebac_gates_admit(self) -> bool | None:
        """Whether this row's save would pass its REBAC gates, decided once per validation.

        REBAC's ``check_save`` runs the save itself in a transaction it rolls
        back: the create candidate for a new row; ``write``, each changed
        field's ``write__`` gate, moving edges, expression reads and redacted
        writes for a saved one. ``True`` when the gates pass. ``False`` when
        they refuse, and for a candidate the rehearsal cannot evaluate (a
        related row that does not exist, a save that refuses its values or
        its actor, a ``ValidationError`` the consumer's own ``save()``
        raises): no elevated answer about other rows is given. ``None`` while
        a decision is pending: a clean that the rehearsed save runs, which
        leaves the cross-row checks to the enclosing call.
        """

        verdict = vars(self).get(_SAVE_VERDICT)
        if verdict is _SAVE_PENDING:
            return None
        if verdict is not None:
            return verdict is True
        deciding = _SAVE_VERDICT in vars(self)
        if deciding:
            vars(self)[_SAVE_VERDICT] = _SAVE_PENDING
        try:
            verdict = self.check_save().allowed
        except DjangoPermissionDenied, ObjectDoesNotExist, TypeError, ValidationError, ValueError:
            verdict = False
        if deciding:
            vars(self)[_SAVE_VERDICT] = verdict
        return verdict

    def proposed_relationships(
        self, *, using: str | None = None
    ) -> Mapping[str, Iterable[SubjectRef | models.Model]]:
        """Relations this row will carry once persisted that are not derivable
        from its fields, keyed by relation name. Consulted by
        ``check_candidate(action)``, the create gate before insert,
        and ``check_access("create")`` on an unsaved
        instance. The complementary owner for field-backed relations is
        ``rebac.field_backing.proposed_forward_relationships``; field-backed
        and const-backed relations belong to the library and must not be
        returned here. Use the supplied write database alias ``using`` when
        resolving subjects. Unreferenced subject iterables are not evaluated.

        This hook is trusted self-assertion. Contributing a fact the row does
        not actually carry after the write can silently grant access; omitting
        a fact it does carry can deny access. The gate does not verify these
        promises after writing. Persist the promised tuples in the same
        transaction. ``bulk_create()`` never calls ``save()``, so bulk paths
        must write the promised tuples themselves.

        Unknown, field-backed, or const-backed relation names raise
        ``SchemaError``. Subject resolution can raise ``NoActorResolvedError``
        for an unsaved or unresolvable proposed model instance.
        """
        return {}

    @classmethod
    def from_db(
        cls, db: Any, field_names: Any, values: Any, *, fetch_mode: Any = None
    ) -> RebacMixin:
        """Instantiate from a row + snapshot loaded field values.

        The snapshot lives on ``instance._rebac_loaded_values`` and powers
        per-field write gates: the save_base owner compares it against the
        current values to detect dirty fields, then re-checks each one
        against ``write__<field>`` if such a permission is declared.

        Deferred fields are skipped (they aren't in ``field_names``); a
        subsequent ``refresh_from_db`` does NOT update the snapshot — that
        would defeat the audit purpose of "what was on the row when the
        actor first loaded it". Pure in-memory; no extra queries.

        A value that can change in place (a JSON object or list, an array) is
        kept frozen (``_Frozen``): the instance holds the loaded object itself,
        and a snapshot that shared it would change with it and report no
        change. A value that cannot be kept at all is kept as ``_UNKNOWN``,
        which equals nothing: its field counts as changed.
        """
        from django.db.models import DEFERRED

        instance = super().from_db(db, field_names, values, fetch_mode=fetch_mode)
        json_columns = _json_columns(cls)
        snapshot: dict[str, Any] = {}
        for name, value in zip(field_names, values, strict=False):
            if value is DEFERRED:
                continue
            if type(value) in _UNCHANGEABLE and name not in json_columns:
                snapshot[name] = value
                continue
            snapshot[name] = _loaded_value(
                value, json=name in json_columns, encoder=json_columns.get(name)
            )
        instance._rebac_loaded_values = snapshot
        instance._rebac_loaded_from = db
        # A setting with no safe reading raises here, as it does at every read.
        # A row whose id cannot be read now (a deferred column, a computed
        # attribute) is left unstamped, and its id is read when it is needed.
        attr = resource_id_attr(cls)
        try:
            instance._rebac_resource_id = str(getattr(instance, attr))
        except Exception:
            pass
        return instance

    def refresh_from_db(
        self,
        using: str | None = None,
        fields: Iterable[str] | None = None,
        from_queryset: models.QuerySet[Any] | None = None,
    ) -> None:
        if fields is not None:
            # Read here after Django has read them: an iterator would be spent.
            fields = list(fields)
        redacted = redacted_fields(self)
        came_from = self._state.db
        elsewhere, reader = self._rebac_refresh_elsewhere(using, from_queryset)
        identity = _identity_field(type(self))
        if reader is not None and fields is not None and identity is not None:
            # The row read there is held under its own identity: loaded with the rest.
            fields = list(dict.fromkeys([*fields, identity.name]))
        super().refresh_from_db(using=using, fields=fields, from_queryset=from_queryset)
        if elsewhere:
            if identity is not None and (
                fields is None or {identity.name, identity.attname} & set(fields)
            ):
                # The identity kept from the first read (for when its field is hidden).
                self._rebac_resource_id = str(getattr(self, identity.attname))
            # The row now holds another database's values: they are what was loaded.
            self._rebac_resnapshot(fields)
        elif came_from is not None and getattr(self, "_rebac_loaded_from", None) == came_from:
            # Placed by the router (another replica, say): the same row wherever it
            # was read, and what was loaded goes with it.
            self._rebac_loaded_from = self._state.db
        if reader is not None:
            from .field_visibility import apply_field_visibility, effective_field_deny_mode

            # The fields hidden on that database are hidden, decided before the
            # fields hidden so far are hidden again: the identity can be one.
            cast(Any, self)._rebac_visibility_marker = None
            apply_field_visibility(
                [self],
                model=type(self),
                actor=reader,
                mode=effective_field_deny_mode(self._rebac_field_deny),
            )
        if redacted:
            from .field_visibility import mark_denied_fields

            mode: FieldDenyMode = (
                "omit" if getattr(self, "_rebac_omitted_fields", frozenset()) else "redact"
            )
            mark_denied_fields(self, redacted, mode=mode)

    def _rebac_refresh_elsewhere(
        self, using: str | None, from_queryset: models.QuerySet[Any] | None
    ) -> tuple[bool, SubjectRef | None]:
        """Whether a refresh reads a row no decision covers, and the actor to decide it for.

        A refresh reads through Django's unscoped base manager, on the strength
        of the decision that loaded the row, taken on the database it was read
        from. Two refreshes have no such decision behind them: one from a
        database that holds other data than the row's, and the first read of a
        row built by hand. Under an actor the row must then be readable where
        it is read (refused here if not), and its hidden fields are those of
        that database (applied after the read).

        The database is the one the caller names (``using``) or the one the
        caller's queryset reads, which is given no hint of the instance: with
        no router it reads the default database, whichever the row came from.
        It holds the row's own data when rows read there are written where
        this one is, as a primary and its replicas are (``_rebac_same_data``).
        A refresh with neither is placed by the router for this instance, a
        deferred field's load among them: it reads the same data and is not
        decided again.
        """
        if self.pk is None:
            # No row is read: the refresh raises Django's ``DoesNotExist``.
            return False, None
        came_from = self._state.db
        if using is not None:
            target = using
        elif from_queryset is not None:
            target = from_queryset.db
        elif came_from is None:
            target = router.db_for_read(type(self), instance=self)
        else:
            return False, None
        if came_from is not None and (target == came_from or self._rebac_same_data(target)):
            return False, None
        resource_type = model_resource_type(self)
        if not resource_type or not app_settings.REBAC_ENABLED:
            return True, None
        actor, unscoped = self.effective_actor(strict=False)
        if unscoped or actor is None:
            return True, None
        from .backends import backend

        action = str(getattr(type(self)._meta, "rebac_default_action", "read"))
        found = self._rebac_identity_on(target)
        if not found or not (
            backend()
            ._check_on(
                target, subject=actor, action=action, resource=ObjectRef(resource_type, found)
            )
            .allowed
        ):
            # Named as the caller named it: the identity stored under the key is
            # not the caller's to learn, nor whether the key holds a row.
            asked = ObjectRef(resource_type, self._rebac_resource_id_for_checks())
            raise PermissionDenied(f"Denied: {actor} cannot {action} {asked}")
        return True, actor

    def _rebac_same_data(self, target: str) -> bool:
        """Whether ``target`` holds this row's own data, by the router's word.

        It does when it is the database this row's writes go to, or when a
        row read there would be written to that same database: a primary and
        its replicas. Two databases that each keep their own rows do not.
        """
        state = self._state
        home = router.db_for_write(type(self), instance=self)
        if target == home:
            return True
        came_from, state.db = state.db, target
        try:
            return bool(router.db_for_write(type(self), instance=self) == home)
        finally:
            state.db = came_from

    def _rebac_identity_on(self, target: str) -> str:
        """The identity of the row a refresh reads on ``target``; empty when it holds none.

        Django refreshes by primary key. Where the identity is another column
        (``Meta.rebac_id_attr``), the row stored there under this key is asked
        about under its own identity, which one statement reads: the instance
        can hold another (a row of another database) or none (one built by hand).
        """
        identity = _identity_field(type(self))
        if identity is None:
            return self._rebac_resource_id_for_checks()
        stored = list(
            type(self)
            ._base_manager.using(target)
            .filter(pk=self.pk)
            .values_list(identity.name, flat=True)[:1]
        )
        return "" if not stored or stored[0] is None else str(stored[0])

    def _rebac_resnapshot(self, fields: Iterable[str] | None) -> None:
        """The loaded values after a refresh from another database: what that refresh loaded.

        A field the refresh did not load keeps a value of the first database on
        a row that is now of the second: nothing says what the second stores,
        and the field counts as changed. It is kept as unknown rather than left
        out, which would say it was deferred, and a row with hidden fields does
        not write a deferred field back.
        """
        meta = type(self)._meta
        named = None if fields is None else set(fields)
        json_columns = _json_columns(type(self))
        snapshot: dict[str, Any] = {}
        for field in meta.concrete_fields:
            attname = field.attname
            if attname not in self.__dict__:
                continue
            if named is not None and not {field.name, attname} & named:
                snapshot[attname] = _UNKNOWN
                continue
            snapshot[attname] = _loaded_value(
                self.__dict__[attname],
                json=attname in json_columns,
                encoder=json_columns.get(attname),
            )
        self._rebac_loaded_values = snapshot
        self._rebac_loaded_from = self._state.db

    def __getstate__(self) -> dict[str, Any]:
        """Strip per-instance REBAC binding before pickling.

        Removes ``_rebac_actor``, ``_rebac_sudo_reason``, the bypass audit
        entry, traversal-reader/loaded-bypass markers, and ``_rebac_loaded_values``
        so a pickled instance cannot smuggle a trusted actor across a process boundary. The receiving end must
        re-attach an actor via middleware / Celery hook (see CLAUDE.md
        § 5 — actor lives on the queryset / instance, not in a ContextVar
        that survives pickling).
        """
        state = super().__getstate__()
        if isinstance(state, dict):
            state.pop("_rebac_actor", None)
            state.pop("_rebac_sudo_reason", None)
            state.pop("_rebac_bypass_entry", None)
            state.pop("_rebac_loaded_values", None)
            state.pop("_rebac_loaded_from", None)
            state.pop("_rebac_field_deny", None)
            state.pop("_rebac_reader", None)
            state.pop("_rebac_reader_field_deny", None)
            state.pop("_rebac_loaded_bypassed", None)
            state.pop(_SAVE_VERDICT, None)
        return state

    # ----- Actor / sudo binding -----

    def with_actor(self, actor: Any) -> Self:
        """Pin a SubjectRef on this instance. Returns self for chaining.

        Mirrors ``RebacQuerySet.with_actor`` — accepts any ``ActorLike``.
        Useful for hand-built instances (``Note(...).with_actor(u).save()``)
        that never flowed through a scoped queryset.

        Binding an actor clears any prior ``instance.sudo()`` on this
        instance — sudo and a pinned actor are mutually exclusive intents,
        same contract as the queryset.
        """
        from .actors import to_subject_ref

        self._rebac_actor = actor if isinstance(actor, SubjectRef) else to_subject_ref(actor)
        state = vars(self)
        state.pop("_rebac_reader", None)
        state.pop("_rebac_reader_field_deny", None)
        state.pop("_rebac_loaded_bypassed", None)
        self._rebac_sudo_reason = None
        self._rebac_bypass_entry = _BypassEntry()
        return self

    def as_user(self, user: Any) -> Self:
        """Typed shorthand: pin a Django ``User`` as the actor.

        Sugar for ``with_actor(to_subject_ref(user))`` — exactly one code
        path lives in ``with_actor``.
        """
        from .actors import to_subject_ref

        return self.with_actor(to_subject_ref(user))

    def as_agent(self, agent: Any, *, on_behalf_of: Any | None = None) -> Self:
        """Typed shorthand: pin an agent acting via a Grant.

        Sugar for ``with_actor(grant_subject_ref(agent, on_behalf_of))``.
        """
        from .actors import grant_subject_ref

        return self.with_actor(grant_subject_ref(agent, on_behalf_of))

    def sudo(self, *, reason: str) -> Self:
        """Bypass REBAC on this instance. Mandatory ``reason``.

        Scope is **this instance only** (CLAUDE.md § 5a). The bypass
        applies to the next ``save()`` / ``delete()`` / ``check_access``
        on this instance. FK / reverse-FK / M2M accessors do not — and
        must not — inherit the flag.
        """
        from .actors import require_sudo_allowed

        require_sudo_allowed(reason)
        self._rebac_sudo_reason = reason
        self._rebac_bypass_entry = _BypassEntry()
        return self

    def unsudo(self) -> Self:
        """Clear this instance's sudo pin without binding an actor.

        Use ``with_actor(actor)`` when the intent is to bind a concrete actor
        and clear sudo in one step; ``unsudo()`` is only the inverse of
        ``sudo(reason=...)`` for actorless paths.
        """
        self._rebac_sudo_reason = None
        self._rebac_bypass_entry = _BypassEntry()
        return self

    def _audit_bypass_once(self) -> None:
        """Share the instance's audit entry, counting only rows not rolled back."""
        from .audit import save_check

        if self._rebac_sudo_reason is None:
            return
        if save_check.get() is not None:
            # Inside a check everything is rolled back: the real save audits it.
            return
        self._rebac_bypass_entry.audit(self._rebac_sudo_reason, actor=self._rebac_actor)

    def is_sudo(self) -> bool:
        return self._rebac_sudo_reason is not None

    def sudo_reason(self) -> str | None:
        """Return this instance's own bypass reason, if pinned."""
        return self._rebac_sudo_reason

    def actor(self) -> SubjectRef | None:
        """Return the pinned actor on this instance, or ``None``."""
        return self._rebac_actor

    def effective_actor(self, *, strict: bool = False) -> tuple[SubjectRef | None, bool]:
        """Return ``(actor_ref, is_unscoped)`` for this instance.

        Explicit instance scope wins over ambient scope: per-instance sudo
        bypasses, a pinned actor scopes, ambient sudo only bypasses when no
        actor is pinned, and ambient ``current_actor()`` is the final scoped
        fallback. In observer mode (``strict=False``), a strict-mode no-actor
        state returns ``(None, False)`` instead of raising.
        """
        from .actors import resolve

        insert = _insert_scope.get()
        if insert is not None and insert[0] is self:
            return insert[1], insert[2]
        result = resolve(
            pinned_actor=self._rebac_actor,
            pinned_sudo=self.is_sudo(),
            mode="row",
            strict=strict,
            subject_label=f"{type(self).__name__}.check_access()",
        )
        if strict and self.is_sudo():
            self._audit_bypass_once()
        return result

    # ----- Check API (Odoo PR #179148 triple) -----

    def check_access(
        self,
        action: str,
        *,
        context: dict[str, Any] | None = None,
        consistency: Consistency | None = None,
    ) -> CheckResult:
        """Three-state check for ``action`` on this instance.

        Resolution order:
          1. Model not wired (no ``rebac_resource_type``) → ``HAS_PERMISSION``
             (mirrors the queryset's no-op behaviour).
          2. Resolve via ``effective_actor(strict=True)``:
             per-instance sudo → pinned actor → ambient sudo → ambient actor
             → strict-mode fallback.
          3. Unscoped/bypass resolution → ``HAS_PERMISSION``.
          4. ``create`` on an unsaved instance asks about the candidate:
             ``check_new`` over the relations its fields and
             ``proposed_relationships()`` give it, the evaluator of the save
             gate, on the instance as it is now (what a ``save()`` override
             prepares later is not seen).  It raises what that evaluation
             raises: an invalid field value, an unavailable related row,
             the hook's own errors.  Any other action on an unsaved instance
             asks the model-level sentinel, which answers for any row of
             the type: its pk may be a stored row's, and its asserted
             relations decide only its creation.
          5. Otherwise ask the backend, on the row's database
             (``rebac.resources.row_alias``): a read question where the row
             was read, any other where its writes go; for a row no read
             produced, where the backend routes the question.
        """
        from .backends import backend

        rebac_type = model_resource_type(self)
        if not rebac_type:
            # Model isn't wired into REBAC — answer permissively to mirror
            # the manager's no-op behaviour.
            return CheckResult.has(reason="no resource type")

        actor, unscoped = self.effective_actor(strict=True)
        if unscoped:
            return CheckResult.has(reason="unscoped")
        assert actor is not None

        if self._state.adding and action == "create":
            # The candidate save() would insert, not "may the actor create any row?".
            # A consistency the backend refuses is refused here too; the
            # candidate's own reads take none.
            validate = getattr(backend(), "_validate_consistency", None)
            if consistency is not None and callable(validate):
                validate(consistency, None)
            return _check_new_model(
                self,
                subject=actor,
                using=router.db_for_write(type(self), instance=self),
                context=context,
            )
        # Empty resource_id on adding is the backend's model-level "any row?"
        # sentinel: an unsaved instance's pk and asserted relations are not
        # evidence about a stored row.
        resource_id = "" if self._state.adding else self._rebac_resource_id_for_checks()
        from .resources import check_row

        return check_row(
            backend(),
            self,
            subject=actor,
            action=action,
            resource=ObjectRef(rebac_type, resource_id),
            context=context,
            consistency=consistency,
        )

    @schema_operation
    def check_candidate(
        self,
        action: str,
        *,
        context: dict[str, Any] | None = None,
        consistency: Consistency | None = None,
    ) -> CheckResult:
        """Check ``action`` on the proposed row, even if its key already exists.

        Use the fields in hand and ``proposed_relationships()`` on the write
        alias. Only the targets they name are real. For ``write`` each inherited
        resource must also allow its proposed values. This never authorizes a
        stored row or rehearses a save.
        """
        from .backends import backend
        from .types import PermissionResult
        from .watch import model_tables

        if not model_resource_type(self):
            return CheckResult.has(reason="no resource type")
        actor, unscoped = self.effective_actor(strict=True)
        if unscoped:
            return CheckResult.has(reason="unscoped")
        assert actor is not None

        active = backend()
        if consistency is not None:
            active._validate_consistency(consistency, None)
        using = router.db_for_write(type(self), instance=self)
        tables = model_tables(type(self)) if action == "write" else (type(self),)
        missing: set[str] | None = None
        for table in tables:
            candidate: models.Model = self
            if table is not type(self):
                if not model_resource_type(table):
                    continue
                # Use the save owner's table list, but never follow a parent
                # descriptor to the values stored before the proposed write.
                candidate = table(
                    **{
                        field.attname: self.__dict__.get(field.attname, models.DEFERRED)
                        for field in table._meta.concrete_fields
                    }
                )
                candidate._state.db = using

            # A deferred column must not refresh the row at the candidate's key.
            # Django assigns the fetch mode on the state itself (Model.from_db);
            # the stubs declare the descriptor without a setter.
            state = cast(Any, candidate._state)
            mode = state.fetch_mode if candidate.get_deferred_fields() else None
            try:
                if mode is not None:
                    state.fetch_mode = models.FETCH_RAISE
                result = _check_new_model(
                    candidate,
                    subject=actor,
                    action=action,
                    using=using,
                    backend=active,
                    context=context,
                )
            finally:
                if mode is not None:
                    state.fetch_mode = mode
            if len(tables) == 1 or result.result is PermissionResult.NO_PERMISSION:
                return result
            if result.result is PermissionResult.CONDITIONAL_PERMISSION:
                if missing is None:
                    missing = set()
                missing.update(result.conditional_on)
        if missing is not None:
            return CheckResult.conditional(missing=tuple(sorted(missing)))
        return CheckResult.has()

    def has_access(
        self,
        action: str,
        *,
        context: dict[str, Any] | None = None,
        consistency: Consistency | None = None,
    ) -> bool:
        """Boolean shorthand. ``CONDITIONAL_PERMISSION`` collapses to ``False``.

        Errors are not collapsed: ``create`` on an unsaved instance raises what
        its candidate check raises (see :meth:`check_access`).
        """
        return self.check_access(action, context=context, consistency=consistency).allowed

    # ----- Field read gates -----

    def with_field_deny(self, mode: FieldDenyMode) -> Self:
        """Override ``REBAC_FIELD_READ_MODE`` for explicit instance redaction."""
        from .field_visibility import validate_field_deny_mode, warn_raise_mode_degrades

        if mode == "raise":
            warn_raise_mode_degrades(stacklevel=2)
        self._rebac_field_deny = validate_field_deny_mode(mode)
        return self

    def denied_read_fields(
        self,
        *,
        context: dict[str, Any] | None = None,
    ) -> frozenset[str]:
        """Return gated field names the current actor may not read on this row."""
        from .conf import app_settings
        from .field_visibility import gated_read_fields
        from .types import PermissionResult

        denied: set[str] = set()
        for field_name in gated_read_fields(type(self)):
            result = self.check_access(f"read__{field_name}", context=context)
            if result.allowed:
                continue
            if (
                result.result is PermissionResult.CONDITIONAL_PERMISSION
                and not app_settings.REBAC_FIELD_READ_FAIL_CLOSED_ON_CONDITIONAL
            ):
                continue
            denied.add(field_name)
        return frozenset(denied)

    def redacted(
        self,
        *,
        mode: FieldDenyMode | None = None,
        context: dict[str, Any] | None = None,
    ) -> Self:
        """Apply the configured field deny mode to this instance in place."""
        from .field_visibility import (
            effective_field_deny_mode,
            mark_denied_fields,
            runtime_field_deny_mode,
            warn_raise_mode_degrades,
        )

        selected = effective_field_deny_mode(mode or self._rebac_field_deny)
        if mode == "raise":
            warn_raise_mode_degrades(stacklevel=2)
        runtime_mode = runtime_field_deny_mode(selected)
        if runtime_mode == "allow":
            return self
        mark_denied_fields(self, self.denied_read_fields(context=context), mode=runtime_mode)
        return self

    def save(self, *args: Any, **kwargs: Any) -> None:
        self._rebac_save(*args, **kwargs)

    def save_base(
        self,
        raw: bool = False,
        force_insert: bool | tuple[ModelBase, ...] = False,
        force_update: bool = False,
        using: str | None = None,
        update_fields: Iterable[str] | None = None,
    ) -> None:
        from .audit import audit_denials, save_check
        from .errors import PermissionDenied
        from .watch import model_write

        alias = using or router.db_for_write(type(self), instance=self)
        unassigned = self.__dict__.get("_rebac_unassigned_redactions")
        if not self._state.adding and unassigned is not None:
            if update_fields is None:
                update_fields = self._rebac_update_fields_excluding(
                    unassigned, compare=_snapshot_covers(type(self), self, alias)
                )
            else:
                update_fields = [
                    name
                    for name in _normalise_update_field_names(
                        sender=type(self), update_fields=update_fields
                    )
                    if name not in unassigned
                ]
            if not update_fields:
                return
        if raw:
            return super().save_base(raw, force_insert, force_update, alias, update_fields)
        try:
            # A refusal is audited by the outermost owner, once its own
            # transaction (model_write always opens one) has unwound.
            with (
                audit_denials(),
                model_write(model=type(self), using=alias, names=update_fields),
            ):
                _gate_save(type(self), self, using=alias, update_fields=update_fields)
                super().save_base(raw, force_insert, force_update, alias, update_fields)
        except PermissionDenied as exc:
            check = save_check.get()
            if check is not None and check.target is self:
                check.denied = exc
            raise

    def delete(
        self, using: str | None = None, keep_parents: bool = False
    ) -> tuple[int, dict[str, int]]:
        from .audit import audit_denials
        from .watch import model_write

        alias = using or router.db_for_write(type(self), instance=self)
        scope = self.effective_actor(strict=bool(model_resource_type(self)))
        with audit_denials(), model_write(model=type(self), using=alias):
            _gate_delete(type(self), self, scope=scope, using=alias)
            with deletion_owner(self, alias, *scope):
                # The tracked base reuses this scope, preserving consumer MRO.
                return super().delete(using=alias, keep_parents=keep_parents)

    def _rebac_save(self, *args: Any, **kwargs: Any) -> None:
        """Keep new resource instances insert-only and exclude redacted update fields.

        Root/guarded explicit redacted writes keep their fail-closed rule.
        Native reached rows exclude only unassigned placeholders; assignments
        are decided by the ordinary write gates in save_base.
        """
        if self._state.adding and model_resource_type(self):
            if kwargs.get("force_update") or kwargs.get("update_fields") is not None:
                raise ValueError(
                    "A new REBAC model instance must be inserted; "
                    "force_update and update_fields are not allowed."
                )
            _actor, unscoped = self.effective_actor(strict=True)
            if not unscoped:
                # Django otherwise attempts UPDATE first for populated primary
                # keys, including parent-table updates during multi-table
                # inheritance saves. An actor's child-create grant cannot
                # authorize those parent writes, so name every concrete table
                # explicitly. Django normalizes force_insert=True to the leaf
                # model only; _save_parents() forces a parent only when that
                # parent is present in this tuple.
                concrete_model = cast(type[models.Model], self._meta.concrete_model)
                kwargs["force_insert"] = (
                    *concrete_model._meta.all_parents,
                    concrete_model,
                )
        if not args and not self._state.adding and kwargs.get("update_fields") is None:
            redacted = redacted_fields(self)
            if redacted:
                alias = kwargs.get("using") or router.db_for_write(type(self), instance=self)
                kwargs["update_fields"] = self._rebac_update_fields_excluding(
                    self.__dict__.get("_rebac_unassigned_redactions", redacted),
                    compare=_snapshot_covers(type(self), self, alias),
                )
        super().save(*args, **kwargs)

    def _rebac_update_fields_excluding(
        self, excluded: frozenset[str], *, compare: bool = True
    ) -> list[str]:
        """The fields a save of a row with hidden fields writes: those that changed.

        ``compare`` is false for a save to another database than the loaded
        values describe (``_snapshot_covers``): they say nothing of the row
        stored there, and every field but the hidden ones is written.
        """
        names: list[str] = []
        loaded: dict[str, Any] | None = getattr(self, "_rebac_loaded_values", None)
        native = self.__dict__.get("_rebac_unassigned_redactions")
        if not compare:
            loaded = None
        for field in type(self)._meta.concrete_fields:
            if field.primary_key:
                continue
            if field.name in excluded or field.attname in excluded:
                continue
            if native is not None and field.name in redacted_fields(self):
                # An assigned redacted field has no comparable loaded value;
                # even assigning the placeholder value explicitly must count.
                names.append(field.name)
                continue
            if loaded is not None:
                if field.attname not in loaded:
                    continue
                current = getattr(self, field.attname, None)
                if loaded[field.attname] == current:
                    continue
            names.append(field.name)
        return names

    def _rebac_resource_id_for_checks(self) -> str:
        attr = resource_id_attr(self)
        redacted = redacted_fields(self)
        field_names = {attr}
        try:
            field = type(self)._meta.get_field(attr)
        except FieldDoesNotExist:
            field = None
        if field is not None:
            field_names.add(field.name)
            field_names.add(getattr(field, "attname", field.name))
        if redacted & field_names:
            stored = getattr(self, "_rebac_resource_id", None)
            if stored is not None:
                return str(stored)
        return str(getattr(self, attr))


class _SaveChecked(BaseException):
    """Raised to roll back ``check_save``'s transaction once the gates passed."""


def _gate_save(
    sender: type[models.Model],
    instance: Any,
    raw: bool = False,
    using: Any = None,
    update_fields: Iterable[str] | None = None,
    **_: Any,
) -> None:
    if raw:
        return
    if not isinstance(instance, RebacMixin):
        return
    if using is not None and not instance._state.adding:
        # Whoever saves it, and whichever fields: the loaded values follow the
        # row to the database its writes go to, before the save moves it there.
        _snapshot_covers(sender, instance, using)
    rebac_type = model_resource_type(sender)
    if not rebac_type:
        # An untyped proxy or child of an edge model is no resource of its
        # own, but it writes the edge's columns.
        if not instance._state.adding:
            actor, unscoped = instance.effective_actor(strict=False)
            if actor is not None and not unscoped:
                _refuse_moving_edge(sender, instance, using=using or router.db_for_write(sender))
        return
    # Share the observer/check API's precedence: a pinned actor outranks
    # ambient sudo, while an explicit instance bypass still wins locally.
    actor, unscoped = instance.effective_actor(strict=True)
    if unscoped:
        return
    assert actor is not None

    is_create = instance._state.adding
    action = "create" if is_create else "write"
    # Every decision of the gate is taken on the alias the save writes to.
    alias = using or router.db_for_write(sender, instance=instance)

    from .backends import backend

    if is_create:
        active_backend = backend()
        result = _check_new_model(
            instance,
            subject=actor,
            using=alias,
            backend=active_backend,
        )
        resource = ObjectRef(rebac_type, "")
    else:
        resource_id = _resource_id_for_existing_instance(sender=sender, instance=instance)
        resource = ObjectRef(rebac_type, resource_id)
        result = backend()._check_on(alias, subject=actor, action=action, resource=resource)
    if not result.allowed:
        raise PermissionDenied(
            f"Denied: {actor} cannot {action} {resource}",
            actor=actor,
            action=action,
            resource=resource,
        )

    # Per-field ``write__<f>`` enforcement — only on UPDATE. On INSERT the
    # row didn't exist, so "loaded values" is empty and every field is
    # trivially "dirty"; gating create on per-field permissions makes no
    # sense (use ``permission create = ...`` for that).
    if not is_create:
        from .audit import naming_denial

        # A refusal by a guard that names no write (the moving edge, a read
        # guard met while an expression resolves) is this save's.
        with naming_denial(actor, "write", resource):
            _refuse_moving_edge(sender, instance, using=alias)
            _enforce_expression_reads(
                sender=sender,
                instance=instance,
                actor=actor,
                resource=resource,
                update_fields=update_fields,
                using=alias,
            )
            _enforce_redacted_field_writes(
                sender=sender,
                instance=instance,
                actor=actor,
                resource=resource,
                update_fields=update_fields,
            )
            _enforce_per_field_writes(
                sender=sender,
                instance=instance,
                actor=actor,
                resource=resource,
                update_fields=update_fields,
                using=alias,
            )


def _refuse_moving_edge(sender: type[models.Model], instance: Any, *, using: str) -> None:
    """Refuse a save that gives a polymorphic edge another target.

    The save writes the row its primary key names, so the target columns are
    compared with that row as stored (and locked), not with what was loaded.
    """
    from django.db.models.expressions import BaseExpression, Combinable

    from .signals import _stored
    from .watch import edge_columns, gate_policy, raise_moving_edge

    names = edge_columns(gate_policy(using), sender)
    if not names or instance.pk is None:
        return
    fields = {
        field for name in names if isinstance(field := sender._meta.get_field(name), models.Field)
    }
    attnames = sorted({field.attname for field in fields})
    stored = _stored(sender, using).filter(pk=instance.pk).values(*attnames).first()
    if stored is None:
        return
    changed = []
    for field in sorted(fields, key=lambda field: field.attname):
        value = getattr(instance, field.attname)
        if (
            isinstance(value, (BaseExpression, Combinable))
            or field.to_python(value) != stored[field.attname]
        ):
            changed.append(field.attname)
    if changed:
        raise_moving_edge(sender, changed)


def _gate_delete(
    sender: type[models.Model],
    instance: Any,
    scope: tuple[SubjectRef | None, bool] | None = None,
    using: str | None = None,
) -> None:
    if not isinstance(instance, RebacMixin):
        return
    rebac_type = model_resource_type(sender)
    if not rebac_type:
        return
    actor, unscoped = scope if scope is not None else instance.effective_actor(strict=True)
    if unscoped:
        return
    if actor is None:
        from .errors import MissingActorError

        raise MissingActorError("Cascaded delete has no actor.")

    from .backends import backend

    resource_id = str(getattr(instance, resource_id_attr(sender)))
    resource = ObjectRef(rebac_type, resource_id)
    # Decided on the alias the delete runs on.
    alias = using or router.db_for_write(sender, instance=instance)
    result = backend()._check_on(alias, subject=actor, action="delete", resource=resource)
    if not result.allowed:
        raise PermissionDenied(
            f"Denied: {actor} cannot delete {resource}",
            actor=actor,
            action="delete",
            resource=resource,
        )


# ---------- Per-field write helpers ----------


def _enforce_expression_reads(
    *,
    sender: type[models.Model],
    instance: Any,
    actor: SubjectRef,
    resource: ObjectRef,
    update_fields: Iterable[str] | None,
    using: str,
) -> None:
    from django.db.models.sql import Query

    from .backends import backend
    from .field_visibility import (
        check_field_access,
        effective_field_deny_mode,
        gated_read_fields,
        runtime_field_deny_mode,
    )
    from .managers import (
        _column_on_model_tables,
        _expression_columns,
        _has_gated_subquery,
        _has_opaque_write_expression,
    )

    gated = gated_read_fields(sender)
    selected = (
        set(_normalise_update_field_names(sender=sender, update_fields=update_fields))
        if update_fields is not None
        else {field.name for field in sender._meta.concrete_fields if not field.primary_key}
    )
    query = Query(sender)
    required: set[str] = set()
    for field in sender._meta.concrete_fields:
        if field.name not in selected:
            continue
        value = getattr(instance, field.attname)
        resolver = getattr(value, "resolve_expression", None)
        if not callable(resolver):
            continue
        resolved = resolver(query)
        if gated and _has_opaque_write_expression(resolved):
            raise PermissionDenied(
                "Write expression has opaque SQL over a model with gated fields.",
                actor=actor,
                action="write",
                resource=resource,
            )
        if (
            runtime_field_deny_mode(effective_field_deny_mode(instance._rebac_field_deny))
            == "allow"
        ):
            continue
        if _has_gated_subquery(resolved):
            raise PermissionDenied(
                "Write expression reads a subquery over gated fields.",
                actor=actor,
                action="write",
                resource=resource,
            )
        required.update(
            column.target.name
            for column in _expression_columns(resolved)
            if _column_on_model_tables(column, sender) and column.target.name in gated
        )
    for field_name in sorted(required):
        if not check_field_access(
            backend(),
            subject=actor,
            action=f"read__{field_name}",
            resource=resource,
            using=using,
        ).allowed:
            raise PermissionDenied(
                f"Write expression reads denied field read__{field_name}.",
                actor=actor,
                action=f"read__{field_name}",
                resource=resource,
            )


def _enforce_redacted_field_writes(
    *,
    sender: type[models.Model],
    instance: Any,
    actor: SubjectRef,
    resource: ObjectRef,
    update_fields: Iterable[str] | None,
) -> None:
    redacted = redacted_fields(instance)
    if "_rebac_unassigned_redactions" in vars(instance):
        redacted &= instance._rebac_unassigned_redactions
    if not redacted or update_fields is None:
        return
    requested = set(_normalise_update_field_names(sender=sender, update_fields=update_fields))
    bad = redacted & requested
    if bad:
        names = ", ".join(sorted(bad))
        raise PermissionDenied(
            f"Cannot write redacted field(s) {names} on {resource}: "
            "read__<field> denied on the loaded instance.",
            actor=actor,
            action="write",
            resource=resource,
        )


def _resource_id_for_existing_instance(*, sender: type[models.Model], instance: Any) -> str:
    attr = resource_id_attr(sender)
    redacted = redacted_fields(instance)
    field_names = {attr}
    try:
        field = sender._meta.get_field(attr)
    except FieldDoesNotExist:
        field = None
    if field is not None:
        field_names.add(field.name)
        field_names.add(getattr(field, "attname", field.name))
    if redacted & field_names:
        stored = getattr(instance, "_rebac_resource_id", None)
        if stored is not None:
            return str(stored)
    return str(getattr(instance, attr))


def _enforce_per_field_writes(
    *,
    sender: type[models.Model],
    instance: Any,
    actor: SubjectRef,
    resource: ObjectRef,
    update_fields: Iterable[str] | None,
    using: str,
) -> None:
    """Re-run ``check_access`` for any dirty field that has a ``write__<f>``
    permission declared on its resource type.

    Called after the resource-level ``write`` check has already passed.
    Honours ``save(update_fields=...)`` when supplied (the caller knows
    what's actually dirty); otherwise falls back to comparing current
    values against the snapshot ``from_db`` stashed on the instance. If
    no snapshot is present (instance hand-built and re-saved as an
    UPDATE — unusual), every non-pk concrete field is treated as dirty
    (conservative; fail-closed).

    Schema lookup goes through ``backend_schema()``: a backend without a
    usable ``schema()`` is an ``ImproperlyConfigured`` error and an exception
    from ``schema()`` propagates, so a dirty gated field is never written for
    want of the schema that declares its gate.

    Pure in-memory comparison; never queries the DB to refresh state.
    """
    definition = backend_schema().get_definition(resource.resource_type)
    if definition is None:
        return
    declared = field_gated_actions(definition, "write")
    if not declared:
        return  # No per-field gates declared — common case, cheap exit.

    dirty = _dirty_field_names(
        sender=sender, instance=instance, update_fields=update_fields, using=using
    )
    if not dirty:
        return

    from .backends import backend

    for field_name in dirty:
        action = f"write__{field_name}"
        if action not in declared:
            continue  # Field inherits the resource-level write (already passed).
        result = backend()._check_on(using, subject=actor, action=action, resource=resource)
        if not result.allowed:
            raise PermissionDenied(
                f"Denied: {actor} cannot {action} {resource} "
                f"(field {field_name!r} requires {action})",
                actor=actor,
                action=action,
                resource=resource,
            )


def _dirty_field_names(
    *,
    sender: type[models.Model],
    instance: Any,
    update_fields: Iterable[str] | None,
    using: str | None = None,
) -> list[str]:
    """Return the list of (field.name) values that have changed.

    Trust order:

    1. If the caller passed ``save(update_fields=[...])``, trust it
       (Django itself only writes those columns). Normalise tokens to
       ``field.name`` so that both ``"folder"`` and ``"folder_id"`` look
       up ``write__folder`` correctly.
    2. Otherwise compare ``_rebac_loaded_values`` (snapshotted in
       ``RebacMixin.from_db``) against the current attribute values for
       every non-pk concrete field. Fields that were deferred at load
       time (absent from the snapshot) are treated as dirty.
    3. If no snapshot exists at all (e.g. hand-built instance being
       re-saved as an UPDATE — rare), conservatively treat every non-pk
       concrete field as dirty.
    4. A save to another database than the snapshot describes compares with
       nothing, and every field it writes counts as changed
       (``_snapshot_covers``). A replica's row saved to its primary is
       compared as ever.
    """
    meta = sender._meta
    if update_fields is not None:
        return _normalise_update_field_names(sender=sender, update_fields=update_fields)

    concrete = [f for f in meta.concrete_fields if not f.primary_key]
    loaded: dict[str, Any] | None = getattr(instance, "_rebac_loaded_values", None)
    if loaded is None or not _snapshot_covers(sender, instance, using):
        return [f.name for f in concrete]

    dirty: list[str] = []
    for field in concrete:
        attname = field.attname
        current = getattr(instance, attname, None)
        if attname not in loaded:
            # Was deferred at load time — can't compare cheaply.
            dirty.append(field.name)
        elif loaded[attname] != current:
            dirty.append(field.name)
    return dirty


def _normalise_update_field_names(
    *,
    sender: type[models.Model],
    update_fields: Iterable[str],
) -> list[str]:
    meta = sender._meta
    names: list[str] = []
    for tok in update_fields:
        try:
            field = meta.get_field(tok)
        except FieldDoesNotExist:
            # Unknown field tag — leave it; Django will reject the save.
            names.append(tok)
            continue
        names.append(field.name)
    return names
