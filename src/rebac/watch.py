"""Which model columns a schema's backings read, and the owners of gated writes.

Nothing here keeps state about application rows.  The watch map says which
models and columns carry permission structure, so that a write to one of them
can be gated; ``model_write`` is the one transaction such a write runs in.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from math import ceil
from threading import Lock
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from django.core.exceptions import FieldDoesNotExist
from django.db import DatabaseError, connections, models, transaction

from ._id import model_identity_fields, resource_id_attr
from .field_backing import (
    ResolvedLineageBacking,
    _relation_path,
    resolve_attribute_backing,
    resolve_const_backing,
    resolve_field_backing,
    resolve_lineage_backing,
)
from .resources import model_for_resource_type, model_for_subject_type
from .schema.ast import AttributeBinding, FieldBinding, Schema

if TYPE_CHECKING:
    from .backends.local import LocalBackend


@dataclass(frozen=True)
class WatchSpec:
    model_label: str
    fields: frozenset[str]
    resource_types: frozenset[str]
    is_mixin: bool
    model: type[models.Model]


class _Watches:
    def __init__(self) -> None:
        self.fields: dict[str, set[str]] = {}
        self.types: dict[str, set[str]] = {}
        self.models: dict[str, type[models.Model]] = {}

    def model(self, model: type[models.Model], resource_type: str) -> None:
        label = model._meta.label_lower
        self.models[label] = model
        self.fields.setdefault(label, set())
        self.types.setdefault(label, set()).add(resource_type)
        pk = model._meta.pk
        if pk is not None:
            self.field(model, pk, resource_type)
        for parent, link in sorted(
            model._meta.parents.items(), key=lambda pair: pair[0]._meta.label_lower
        ):
            self.model(parent, resource_type)
            if link is not None:
                self.field(model, link, resource_type)

    def field(self, model: type[models.Model], field: Any, resource_type: str) -> None:
        for owner in (model, getattr(field, "model", model)):
            label = owner._meta.label_lower
            self.models[label] = owner
            self.types.setdefault(label, set()).add(resource_type)
            names = self.fields.setdefault(label, set())
            names.update(
                value
                for attr in ("name", "attname", "column")
                if (value := getattr(field, attr, None))
            )

    def identity(self, model: type[models.Model], attr: str, resource_type: str) -> None:
        self.model(model, resource_type)
        try:
            field, _ = model_identity_fields(model, attr)
        except ValueError, FieldDoesNotExist:
            return  # E014 reports the unsupported identity separately.
        self.field(model, field, resource_type)

    def path(self, model: type[models.Model], path: str, resource_type: str) -> None:
        self.model(model, resource_type)

        def visit(model: type[models.Model], field: Any, prefix: str) -> None:
            self.field(model, field, resource_type)
            if not field.is_relation:
                return
            # Django resolves forward, reverse, M2M, and MTI joins here, including
            # the through model and to_field columns. No parallel path resolver.
            for info in getattr(field, "path_infos", ()):
                for options in (info.from_opts, info.to_opts):
                    self.model(options.model, resource_type)
                join = info.join_field
                forward = getattr(join, "field", join)
                for left, right in getattr(forward, "related_fields", ()):
                    self.field(left.model, left, resource_type)
                    self.field(right.model, right, resource_type)
            target = getattr(field, "related_model", None)
            if not isinstance(target, type) or not issubclass(target, models.Model):
                return
            # GenericRelation's object-id join also depends on content_type.
            for attr in ("object_id_field_name", "content_type_field_name"):
                name = getattr(field, attr, None)
                if name:
                    self.field(target, target._meta.get_field(name), resource_type)
            self.model(target, resource_type)

        _relation_path(model, path, lookup=True, visit=visit)

    def freeze(self) -> Mapping[str, WatchSpec]:
        from .mixins import RebacTrackedMixin

        return MappingProxyType(
            {
                label: WatchSpec(
                    label,
                    frozenset(self.fields[label]),
                    frozenset(self.types[label]),
                    issubclass(self.models[label], RebacTrackedMixin),
                    self.models[label],
                )
                for label in sorted(self.models)
            }
        )


def watched_for(schema: Schema) -> Mapping[str, WatchSpec]:
    """Resolve every backing's mutable columns without querying model rows."""
    watches = _Watches()
    for definition in sorted(schema.definitions, key=lambda d: d.resource_type):
        type_ = definition.resource_type
        for relation in sorted(definition.relations, key=lambda r: r.name):
            for field in resolve_field_backing(definition, relation):
                watches.identity(field.source_model, field.source_id_attr, type_)
                watches.identity(field.target_model, field.target_id_attr, type_)
                watches.path(field.source_model, field.path, type_)
                if field.generic is not None:
                    # The content type is the other half of the reference.
                    content_type = field.source_model._meta.get_field(field.generic.ct_field)
                    watches.field(field.source_model, content_type, type_)
                for lookup in sorted(field.filters):
                    watches.path(field.source_model, lookup, type_)
            attribute = resolve_attribute_backing(definition, relation)
            if attribute is not None:
                watches.identity(attribute.target_model, attribute.target_id_attr, type_)
                watches.path(attribute.target_model, attribute.field.name, type_)
                for lookup in sorted(attribute.filters):
                    watches.path(attribute.target_model, lookup, type_)
            const = resolve_const_backing(definition, relation)
            if const is not None:
                watches.identity(const.source_model, resource_id_attr(const.source_model), type_)
                for lookup in sorted(const.filters):
                    watches.path(const.source_model, lookup, type_)
            lineage = resolve_lineage_backing(definition, relation)
            if lineage is not None:
                watches.identity(lineage.model, lineage.identity, type_)
                for column in lineage.columns():
                    watches.field(lineage.model, column, type_)
    return watches.freeze()


def generic_columns(
    schema: Schema,
    *,
    parents: dict[models.Field[Any, Any], set[tuple[str, str]]] | None = None,
) -> Mapping[str, frozenset[str]]:
    """The content-type and object-id columns of GenericForeignKey backings, by model."""
    found: dict[str, set[str]] = {}
    for definition in sorted(schema.definitions, key=lambda d: d.resource_type):
        for relation in sorted(definition.relations, key=lambda r: r.name):
            for field in resolve_field_backing(definition, relation):
                if field.generic is None:
                    continue
                if parents is not None:
                    parents.setdefault(field.type_column, set()).add(field.target_key)
                names = found.setdefault(field.source_model._meta.label_lower, set())
                for name in (field.generic.ct_field, field.generic.fk_field):
                    column = field.source_model._meta.get_field(name)
                    names.update({column.name, getattr(column, "attname", column.name)})
    return MappingProxyType({label: frozenset(names) for label, names in found.items()})


def edge_columns(policy: GatePolicy | None, model: type[models.Model]) -> frozenset[str]:
    """The GenericForeignKey backing columns a write to ``model`` can change.

    Names and attnames, of the model and of every model whose table the write
    reaches (a proxy's concrete model, a multi-table child's ancestors).
    """
    if policy is None:
        return frozenset()
    return frozenset(
        name
        for owner in model_tables(model)
        for name in policy.edges.get(owner._meta.label_lower, frozenset())
    )


def refuse_moving_edges(
    policy: GatePolicy | None, model: type[models.Model], names: Iterable[str]
) -> None:
    """Refuse a statement that writes the target columns of a polymorphic edge.

    The gates check the edge as stored; the row it would name is not checked,
    so under an actor an edge is deleted and created, never moved.  A
    statement's assigned values are not evaluated here: naming the columns
    is enough.
    """
    changed = sorted(edge_columns(policy, model).intersection(names))
    if changed:
        raise_moving_edge(model, changed)


def raise_moving_edge(model: type[models.Model], changed: Iterable[str]) -> None:
    from .errors import PermissionDenied

    raise PermissionDenied(
        f"Cannot change {', '.join(changed)} of {model.__name__} under an actor: an edge's "
        "target is not moved. Delete the edge and create a new one."
    )


def codec_fields(schema: Schema) -> tuple[tuple[type[models.Model], str], ...]:
    """Identity/attribute columns requiring codecs, excluding fixed anchors."""
    result: dict[tuple[str, str], tuple[type[models.Model], str]] = {}

    def add(model: type[models.Model], attr: str) -> None:
        result[model._meta.label_lower, attr] = (model, attr)

    for definition in sorted(schema.definitions, key=lambda d: d.resource_type):
        model = model_for_resource_type(definition.resource_type)
        if model is not None:
            add(model, resource_id_attr(model))
        for relation in definition.relations:
            if isinstance(relation.backing, (FieldBinding, AttributeBinding)):
                for allowed in relation.allowed_subjects:
                    target = model_for_subject_type(allowed.type)
                    if target is not None:
                        add(*target)
            for field in resolve_field_backing(definition, relation):
                add(field.source_model, field.source_id_attr)
                add(field.target_model, field.target_id_attr)
            attribute = resolve_attribute_backing(definition, relation)
            if attribute is not None:
                add(attribute.target_model, attribute.target_id_attr)
                if (
                    isinstance(relation.backing, AttributeBinding)
                    and relation.backing.resource is None
                ):
                    add(attribute.target_model, attribute.field.name)
    return tuple(result[key] for key in sorted(result))


def model_tables(model: type[models.Model]) -> tuple[type[models.Model], ...]:
    """Include proxy targets and every concrete ancestor of an MTI write."""
    concrete = model._meta.concrete_model
    assert concrete is not None
    return tuple(
        dict.fromkeys(
            (model, concrete, *(parent for parent in concrete._meta.all_parents if parent))
        )
    )


def _inherited_specs(
    watched: Mapping[str, WatchSpec], model: type[models.Model]
) -> list[WatchSpec]:
    return [
        watch
        for candidate in model_tables(model)
        if (watch := watched.get(candidate._meta.label_lower)) is not None
        and watch.model is candidate
    ]


def inherited_watch(
    watched: Mapping[str, WatchSpec], model: type[models.Model]
) -> WatchSpec | None:
    """What a write to ``model``'s rows can change: its own watch, and those of
    the models whose tables its rows span (a proxy's concrete model, a
    multi-table child's ancestors)."""
    specs = _inherited_specs(watched, model)
    if not specs:
        return None
    if len(specs) == 1 and specs[0].model is model:
        return specs[0]
    return WatchSpec(
        model._meta.label_lower,
        frozenset().union(*(watch.fields for watch in specs)),
        frozenset().union(*(watch.resource_types for watch in specs)),
        any(watch.is_mixin for watch in specs),
        model,
    )


def model_is_watched(
    watched: Mapping[str, WatchSpec] | None,
    model: type[models.Model],
    names: Iterable[str] | None = None,
) -> bool:
    # None asks only already validated decision generations, without resolving
    # a backend or reading a policy revision on the written database alias.
    if watched is None:
        if any(owner._meta.app_label == "rebac" for owner in model_tables(model)):
            return False
        from .backends.local import _backend_registry_lock, _db_loaded_backends

        with _backend_registry_lock:
            backends = tuple(_db_loaded_backends)
        for backend in backends:
            with backend._schema_lock:
                maps = tuple(
                    facts.watched
                    for facts in backend._schema_facts_memo.values()
                    if facts.watched is not None
                )
            if any(model_is_watched(mapping, model, names) for mapping in maps):
                return True
        return False
    specs = _inherited_specs(watched, model)
    if names is None:
        return bool(specs)
    normalized = set(names)
    for field in model._meta.concrete_fields:
        if field.name in normalized or field.attname in normalized:
            normalized.update((field.name, field.attname))
    return any(normalized & watch.fields for watch in specs)


@dataclass(frozen=True)
class GatePolicy:
    """What the write gates need of the installed policy."""

    schema: Schema
    watched: Mapping[str, WatchSpec]
    # The columns of a GenericForeignKey backing, by model label: an edge is
    # not moved under an actor.
    edges: Mapping[str, frozenset[str]]
    type_columns: frozenset[models.Field[Any, Any]]
    lineages: Mapping[str, tuple[ResolvedLineageBacking, ...]]

    def lineages_for(
        self,
        model: type[models.Model],
        names: Iterable[str] | None = None,
    ) -> tuple[ResolvedLineageBacking, ...]:
        changed = None if names is None else set(names)
        return tuple(
            lineage
            for owner in model_tables(model)
            for lineage in self.lineages.get(owner._meta.label_lower, ())
            if changed is None
            or any({column.name, column.attname} & changed for column in lineage.columns())
        )

    def has_node(self, resource_type: str, name: str) -> bool:
        definition = self.schema.get_definition(resource_type)
        return definition is not None and (
            any(permission.name == name for permission in definition.permissions)
            or any(relation.name == name for relation in definition.relations)
        )

    def gates_edges(self, resource_type: str) -> bool:
        """Whether a write that changes this type's backed edges is gated.

        Every definition that declares a permission is; one without any (a
        subject type such as ``auth/user``) is not. A gated type checks
        ``write``, and refuses the write when it declares no ``write``.
        """
        definition = self.schema.get_definition(resource_type)
        return definition is not None and bool(definition.permissions)


_lock = Lock()
_policies: OrderedDict[int, tuple[Schema, GatePolicy]] = OrderedDict()
# Each open write's gate policy and a completed unowned/collector backing
# change observed by its signal fallback. The write owner consumes that flag.
_open: ContextVar[Mapping[str, tuple[GatePolicy | None, bool]]] = ContextVar(
    "rebac_model_writes", default=MappingProxyType({})
)


def in_model_write(using: str) -> bool:
    """Whether this alias is inside an owning write, including its read gates."""
    return using in _open.get()


def reset() -> None:
    with _lock:
        _policies.clear()


def published_revision(using: str, backend: LocalBackend) -> str | None:
    """The policy revision published on the alias, if any, so that there are writes to gate.

    Before the first ``sync`` there is none: a write proceeds and reads stay
    closed.  While migrations run, the library's own tables can be missing or
    lack a column; the revision cannot be read then, and the answer is the
    same.  Any other failure of the read (a cancelled statement, a timeout, a
    lost connection, a refused privilege) is raised: it says nothing about the
    policy, and a write that could not ask must not go ungated.  Inside a
    transaction the read has its own savepoint, so a failure leaves the
    caller's transaction usable.  A manual schema is always published.
    """
    from .models.generation import SchemaGeneration

    if backend._schema_is_manual:
        return backend._manual_schema_revision()
    connection = connections[using]

    def guard() -> Any:
        return transaction.atomic(using=using) if connection.in_atomic_block else nullcontext()

    try:
        with guard():
            return SchemaGeneration.objects.revision(using)
    except DatabaseError as failure:
        # The catalog decides, not the error's class or text: both differ by vendor.
        table = SchemaGeneration._meta.db_table
        column = next(
            field.column
            for field in SchemaGeneration._meta.concrete_fields
            if field.name == "revision"
        )
        try:
            with guard(), connection.cursor() as cursor:
                migrated = table in connection.introspection.table_names(cursor) and any(
                    found.name == column
                    for found in connection.introspection.get_table_description(cursor, table)
                )
        except DatabaseError:
            # The catalog cannot be read either: nothing shows an unmigrated alias.
            raise failure from None
        if migrated:
            raise
        return None


def gate_policy(using: str, backend: LocalBackend | None = None) -> GatePolicy | None:
    """The schema and watch map to gate writes on ``using`` with, if any.

    Inside a ``model_write`` it is the policy that write started with: one
    write is gated by one policy, however many rows and owners it nests.
    """
    from .backends import backend as active_backend

    if backend is None:
        held = _open.get()
        if using in held:
            return held[using][0]
    from .models import SchemaDefinition

    active = backend if backend is not None else active_backend()
    revision = published_revision(using, active)
    if not revision:
        return None
    # Where the schema lives on the written alias, the revision just read is
    # the one to load it at: one read per gated write.
    stored = not active._schema_is_manual and using == SchemaDefinition.objects.db
    schema = active._schema_snapshot(revision if stored else None).schema
    with _lock:
        kept = _policies.get(id(schema))
        if kept is not None and kept[0] is schema:
            _policies.move_to_end(id(schema))
            return kept[1]
    lineages: dict[str, list[ResolvedLineageBacking]] = {}
    for definition in sorted(schema.definitions, key=lambda d: d.resource_type):
        for relation in sorted(definition.relations, key=lambda r: r.name):
            resolved = resolve_lineage_backing(definition, relation)
            if resolved is not None:
                lineages.setdefault(resolved.model._meta.label_lower, []).append(resolved)
    parents: dict[models.Field[Any, Any], set[tuple[str, str]]] = {}
    policy = GatePolicy(
        schema,
        watched_for(schema),
        generic_columns(schema, parents=parents),
        frozenset(parents),
        MappingProxyType({label: tuple(values) for label, values in sorted(lineages.items())}),
    )
    with _lock:
        _policies[id(schema)] = schema, policy
        while len(_policies) > 64:
            _policies.popitem(last=False)
    return policy


# Only invalidation generations survive a unit. The natural keys themselves
# belong to the evaluator. A Django field names its concrete model and attname.
_column_generations: dict[tuple[str, models.Field[Any, Any]], int] = {}


def _column_generation(using: str, column: models.Field[Any, Any]) -> int | None:
    """Decline observation while this thread's write can still roll back."""
    from .backends.local import _transaction_marker, _uncommitted_transactions

    key = using, column
    written = _uncommitted_transactions()
    pending = written.get(key)
    if pending is not None:
        if _transaction_marker(connections[using]) is pending:
            return None
        del written[key]
    return _column_generations.get(key, 0)


def _columns_changed(
    policy: GatePolicy,
    model: type[models.Model],
    using: str,
    names: Iterable[str] | None = None,
) -> None:
    """Invalidate at the owning write, and again for concurrent readers at commit."""
    if not policy.type_columns:
        return
    tables = model_tables(model)
    changed = tuple(
        column
        for column in policy.type_columns
        if column.model in tables
        and (names is None or column.name in names or column.attname in names)
    )
    if not changed:
        return
    from .backends.local import _transaction_marker, _uncommitted_transactions

    marker = _transaction_marker(connections[using])
    assert marker is not None
    written = _uncommitted_transactions()

    def invalidate() -> None:
        with _lock:
            for column in changed:
                key = using, column
                _column_generations[key] = _column_generations.get(key, 0) + 1

    def committed() -> None:
        for column in changed:
            key = using, column
            if written.get(key) is marker:
                del written[key]
        invalidate()

    invalidate()
    for column in changed:
        written[using, column] = marker
    transaction.on_commit(committed, using=using)


@contextmanager
def model_write(
    *, model: type[models.Model], using: str, names: Iterable[str] | None = None
) -> Iterator[bool]:
    """One transaction around a source write; yields whether it must be gated.

    The value is true when the installed policy reads a column this write can
    change. With scope reuse opted in, successful backing writes invalidate the
    existing decision generation here, including signal-free through writes.
    """
    held = _open.get()
    policy = gate_policy(using)
    if names is not None and policy is not None and policy.type_columns:
        names = frozenset(names)
    token = _open.set({**held, using: (policy, False)}) if using not in held else None
    try:
        with transaction.atomic(using=using):
            yield policy is not None and model_is_watched(policy.watched, model, names)
            if policy is not None:
                _columns_changed(policy, model, using, names)
            from .conf import app_settings

            if app_settings.REBAC_EVALUATOR_SCOPE_REUSE and (
                _open.get()[using][1] or model_is_watched(None, model, names)
            ):
                from .backends.local import mark_relationships_changed

                # One owner handles saves, deletes and bulk/through operations.
                # A denied/rolled-back body does not reach this successful exit.
                mark_relationships_changed(using=using)
                _open.set({**_open.get(), using: (policy, False)})
    finally:
        if token is not None:
            _open.reset(token)


KEY_CHUNK = 5000


def statement_keys(queryset: models.QuerySet[Any]) -> list[Any]:
    """The primary keys of the rows a queryset write is about to change.

    A gate decides on exactly these rows, reading their stored values under a
    row lock, and the write changes exactly these rows.  A row that starts
    matching the caller's filter in between is neither gated nor written.
    """
    return list(queryset.order_by("pk").values_list("pk", flat=True))


def by_key[Rows: models.QuerySet[Any]](
    rows: Rows, keys: Sequence[Any], *, values: dict[str, Any] | None = None
) -> Iterator[tuple[Sequence[Any], Rows]]:
    """Yield key batches and their restricted querysets, including one empty pair.

    The library passes ``values`` to budget for its own update assignments.
    """
    from django.core.exceptions import EmptyResultSet, FullResultSet

    if not keys:
        yield (), rows.filter(pk__in=())
        return

    using = rows.db
    # Use the portable ceiling even with client binding.
    budget = min(32766, connections[using].features.max_query_params or 32766)
    case_cost = 0
    if values:
        from django.db.models.sql.subqueries import UpdateQuery

        query: Any = rows.query.chain(UpdateQuery)
        query.add_update_values(values)
        policy = gate_policy(using)
        for update in (query, *query.get_related_updates()):
            compiler = update.get_compiler(using)
            for field, _, value in update.values:
                if callable(getattr(value, "resolve_expression", None)):
                    # The gate's SELECT evaluates the original expression.
                    value = value.resolve_expression(update, allow_joins=False, for_save=True)
                    budget -= len(compiler.compile(value)[1])
                    if policy is not None and model_is_watched(
                        policy.watched, rows.model, (field.attname,)
                    ):
                        case_cost += 2  # WHEN key THEN computed value, for each field.
                else:
                    budget -= 1

    per_key = 1 + case_cost  # One IN parameter plus any update assignments.
    size = max(1, min(KEY_CHUNK, budget // per_key))
    start = 0
    while start < len(keys):
        chunk = tuple(keys[start : start + size])
        selected = rows.filter(pk__in=chunk)
        # Compile the restricted SELECT on its own alias. Its lazy scope can
        # bind the keys again, in a different number of slots as the list shrinks.
        try:
            bound = len(selected.query.clone().get_compiler(using=using).as_sql()[1])
        except EmptyResultSet, FullResultSet:
            bound = 0
        excess = bound + case_cost * len(chunk) - budget
        if excess > 0 and len(chunk) > 1:
            # Trim the excess, at most halving before measuring the new scope.
            size = max(len(chunk) // 2, len(chunk) - ceil(excess / per_key))
            continue
        yield chunk, selected
        start += len(chunk)
