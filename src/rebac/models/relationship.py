"""Relationship — Tier 3 core REBAC store.

Wire-shape mirrors `authzed.api.v1.Relationship` exactly. Renames are breaking.

Two LocalBackend storage shapes coexist:

  - ``Relationship`` (denormalized) — the historical shape with four wide
    CharField columns. Default in 0.4.
  - ``RelationshipRegistry`` (registry) — same wire-shape, but the four
    string columns become two integer FKs into ``RebacResource``. Opt-in
    via ``REBAC_LOCAL_BACKEND_STORAGE='registry'``.

Both tables ship on disk; ``rebac.models.active_relationship_model()``
returns the one selected by the setting. The wire shape (``RelationshipTuple``
+ string kwargs to the active manager) is invariant across modes.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from copy import copy
from typing import Any, Literal, Self, cast

from django.db import connections, models, router, transaction
from django.db.models import F, Q
from django.db.models.expressions import BaseExpression, Col
from django.db.models.fields.tuple_lookups import (
    Tuple,
    TupleGreaterThanOrEqual,
    TupleLessThanOrEqual,
)
from django.db.models.functions import Length
from django.db.models.lookups import Exact, In, IsNull
from django_cte import CTE, with_cte

from ..caveats import instance_key
from ..conf import app_settings
from ..errors import RelationshipReadError
from ..types import ObjectRef, RelationshipTuple, SubjectRef

WIRE_VALUE_FIELDS = (
    "resource_type",
    "resource_id",
    "relation",
    "subject_type",
    "subject_id",
    "optional_subject_relation",
    "caveat_name",
)
WIRE_IDENTITY_FIELDS = WIRE_VALUE_FIELDS[:-1]

WIRE_PROJECTION_FIELDS = (
    "resource_type",
    "resource_id",
    "relation",
    "subject_type",
    "subject_id",
    "subject_relation",
    "caveat_name",
    "caveat_context",
    "expires_at",
)

_REGISTRY_WIRE_FIELD_MAP = {
    "resource_type": "resource_fk__resource_type",
    "resource_id": "resource_fk__resource_id",
    "subject_type": "subject_fk__resource_type",
    "subject_id": "subject_fk__resource_id",
}


def _unique_probe[T: models.QuerySet[Any]](rows: T) -> T:
    """Keep the planner limit only where a unique probe may appear inside IN.

    Callers constrain a complete unique key, so removing the redundant slice
    cannot add a row. MySQL/MariaDB refuse even scalar LIMIT subqueries in IN;
    PostgreSQL needs the limit to retain the complete-key capture index plan.
    """
    return rows[:1] if connections[rows.db].features.allow_sliced_subqueries_with_in else rows


def _wire_identity(tuple_: RelationshipTuple) -> dict[str, str]:
    return {
        "resource_type": tuple_.resource.resource_type,
        "resource_id": tuple_.resource.resource_id,
        "relation": tuple_.relation,
        "subject_type": tuple_.subject.subject_type,
        "subject_id": tuple_.subject.subject_id,
        "optional_subject_relation": tuple_.subject.optional_relation,
    }


def _tuple_of(row: Mapping[str, Any]) -> RelationshipTuple:
    """Convert the shared stored wire projection, preserving audit metadata."""
    return RelationshipTuple(
        resource=ObjectRef(row["resource_type"], row["resource_id"]),
        relation=row["relation"],
        subject=SubjectRef.of(row["subject_type"], row["subject_id"], row["subject_relation"]),
        caveat_name=row["caveat_name"],
        caveat_context=row["caveat_context"],
        expires_at=row["expires_at"],
    )


def _owned_instance_save(
    row: Relationship | RelationshipRegistry, save: Callable[[], None], using: str | None
) -> None:
    from .._storage import guard_relationship_write
    from ..backends.local import mark_relationships_changed

    using = using or router.db_for_write(type(row), instance=row)
    guard_relationship_write(using, type(row))
    with transaction.atomic(using=using):
        save()
    mark_relationships_changed()


def _owned_instance_delete(
    row: Relationship | RelationshipRegistry,
    delete: Callable[[], tuple[int, dict[str, int]]],
    using: str | None,
) -> tuple[int, dict[str, int]]:
    from ..backends.local import mark_relationships_changed

    using = using or router.db_for_write(type(row), instance=row)
    with transaction.atomic(using=using):
        result = delete()
    if result[0]:
        mark_relationships_changed()
    return result


def _identity_query(identities: Iterable[ObjectRef], *, include_subjects: bool) -> Q:
    query = Q()
    for identity in sorted(set(identities), key=str):
        query |= Q(resource_type=identity.resource_type, resource_id=identity.resource_id)
        if include_subjects:
            query |= Q(subject_type=identity.resource_type, subject_id=identity.resource_id)
    return query


class _RelationshipReferencesQuerySet[T: models.Model](models.QuerySet[T]):
    """One stored wire-identity predicate shared by both native storage shapes."""

    def frontier_fields(self, *, upper_bound: bool) -> tuple[str, ...]:
        return ("resource_type", "resource_id", "relation")

    def _read_projection(
        self, condition: Q | None = None, *, identity_probes: bool = False
    ) -> models.QuerySet[Any]:
        rows = cast(
            models.QuerySet[Any], cast(Any, self).wire_projection(identity_probes=identity_probes)
        )
        return rows.filter(condition) if condition is not None else rows

    def _wire_entering(
        self,
        frontier: CTE,
        edges: Q,
        *,
        upper_bound: bool,
        component: frozenset[tuple[str, str]],
    ) -> models.QuerySet[Any]:
        """Project stored sets entering a typed recursive frontier."""
        return cast(
            models.QuerySet[Any],
            frontier.join(
                cast(Any, self).wire_projection().filter(edges),
                subject_type=frontier.col.resource_type,
                subject_id=frontier.col.resource_id,
                subject_relation=frontier.col.relation,
            )
            .order_by()
            .values(*self.frontier_fields(upper_bound=upper_bound)),
        )

    _identity_arity = 6

    def _snapshot_batch_size(self) -> int:
        features = connections[self.db].features
        # Two bounds, including the expression prefix. Wire identities are
        # checked against the actual projected values after this read.
        return min(200, (features.max_query_params or 65535) // (2 * (self._identity_arity + 1)))

    def _identity_refs(self, tuples: Iterable[RelationshipTuple]) -> dict[tuple[str, str], int]:
        return {}

    def _wire_identity_probes(self) -> dict[str, models.Subquery]:
        # This layout already stores all wire components on the relationship.
        return {}

    def select_for_update(
        self,
        nowait: bool = False,
        skip_locked: bool = False,
        of: Sequence[str] = (),
        no_key: bool = False,
    ) -> Self:
        # An exact batch can prescribe a lock target without taking a lock
        # during an ordinary read. Django otherwise resets it on a bare call.
        if not of and not self.query.select_for_update:
            of = self.query.select_for_update_of
        return super().select_for_update(nowait, skip_locked, of, no_key)

    def _identity_key(
        self, tuple_: RelationshipTuple, refs: Mapping[tuple[str, str], int]
    ) -> Mapping[str, str | int]:
        """Return this layout's complete native unique key."""
        return _wire_identity(tuple_)

    def _identity_candidates(self, key: Mapping[str, str | int]) -> Self:
        """Select exactly one native key through the complete capture index.

        The capture index prefixes the complete key with Length(relation), an
        expression the short read/FK indexes cannot match. Equal tuple bounds
        therefore cannot degrade to a prefix probe plus filtering/sorting at
        empty estimates. The redundant length changes no identity comparison.
        Every identity column is non-null. The probe retains LIMIT 1 on PostgreSQL:
        it estimates the range from its length prefix, and the limit makes it
        choose the capture index's first matching row over a broad bitmap walk.
        SQLite uses its complete unique-key equality lookup instead. A complete
        key still selects at most one row where sliced IN probes are unsupported.
        """
        connection = connections[self.db]
        if connection.vendor == "sqlite" or not connection.features.allow_sliced_subqueries_with_in:
            return self.filter(**key).order_by()
        columns: tuple[BaseExpression, ...] = tuple(
            cast("models.Field[Any, Any]", self.model._meta.get_field(field)).get_col(
                self.model._meta.db_table
            )
            for field in key
        )
        values = (
            len(str(key["relation"])),
            *(key[cast(Col, column).target.attname] for column in columns),
        )
        columns = (Length("relation"), *columns)
        return self.filter(
            Q(TupleGreaterThanOrEqual(columns, values)) & Q(TupleLessThanOrEqual(columns, values))
        ).order_by(Length("relation"), *key)

    def _probe_column(self, expression: Any, expected: set[str]) -> str:
        """Validate a resolved native column before preparing a value binding."""
        if not isinstance(expression, Col):
            raise RuntimeError("Unexpected prepared identity probe expression")
        name = expression.target.attname
        if name not in expected or expression.target is not self.model._meta.get_field(name):
            raise RuntimeError(f"Unexpected prepared identity probe column: {name}")
        return name

    def _equality_probe(
        self, fields: Iterable[str]
    ) -> Callable[[Mapping[str, str | int]], _RelationshipReferencesQuerySet[T]]:
        """Bind the validated column names of an owned equality template."""
        expected = set(fields)
        where = self.query.where
        bindings: list[tuple[Exact, str]] = []
        found: set[str] = set()
        if where.negated or where.connector != Q.AND:
            raise RuntimeError("Unexpected prepared identity probe predicate")
        for child in cast(list[Any], where.children):
            if not isinstance(child, Exact):
                raise RuntimeError("Expected equality in prepared identity probe")
            name = self._probe_column(child.lhs, expected)
            if name in found:
                raise RuntimeError(f"Duplicate prepared identity probe column: {name}")
            found.add(name)
            bindings.append((child, name))
        if found != expected:
            raise RuntimeError("Missing prepared identity probe columns")

        def bind(key: Mapping[str, str | int]) -> _RelationshipReferencesQuerySet[T]:
            bound = self.all()
            children: list[Any] = []
            for lookup, name in bindings:
                fresh = copy(lookup)
                fresh.rhs = key[name]
                children.append(fresh)
            bound.query.where.children = children
            return bound

        return bind

    def _identity_probe(
        self, example: Mapping[str, str | int]
    ) -> Callable[[Mapping[str, str | int]], _RelationshipReferencesQuerySet[T]]:
        """Prepare an operation-local Django probe, binding fresh literal bounds.

        Reuse only the resolved query structure, never results or compiled SQL.
        Validate its complete column mapping once; every later value is bound
        by that column's name, independent of mapping or lookup child order.
        """
        template = _unique_probe(self._identity_candidates(example))
        connection = connections[self.db]
        if connection.vendor == "sqlite" or not connection.features.allow_sliced_subqueries_with_in:
            return template._equality_probe(example)
        where = template.query.where
        if where.negated or where.connector != Q.AND or len(where.children) != 2:
            raise RuntimeError("Expected two prepared identity probe bounds")
        bounds: list[
            tuple[TupleGreaterThanOrEqual | TupleLessThanOrEqual, tuple[tuple[str, bool], ...]]
        ] = []
        expected = set(example)
        kinds = set()
        for child in cast(list[Any], where.children):
            if type(child) not in (TupleGreaterThanOrEqual, TupleLessThanOrEqual):
                raise RuntimeError("Unexpected prepared identity probe bound")
            lookup = cast(TupleGreaterThanOrEqual | TupleLessThanOrEqual, child)
            if not isinstance(lookup.lhs, Tuple):
                raise RuntimeError("Expected tuple columns in prepared identity probe")
            columns = []
            for expression in lookup.lhs.get_source_expressions():
                length = isinstance(expression, Length)
                if length:
                    arguments = expression.get_source_expressions()
                    if len(arguments) != 1:
                        raise RuntimeError("Unexpected prepared identity probe length")
                    expression = arguments[0]
                name = self._probe_column(expression, {"relation"} if length else expected)
                columns.append((name, length))
            native = [name for name, length in columns if not length]
            if (
                len(native) != len(expected)
                or set(native) != expected
                or [column for column in columns if column[1]] != [("relation", True)]
            ):
                raise RuntimeError("Incomplete prepared identity probe tuple")
            kinds.add(type(lookup))
            bounds.append((lookup, tuple(columns)))
        if kinds != {TupleGreaterThanOrEqual, TupleLessThanOrEqual} or bounds[0][1] != bounds[1][1]:
            raise RuntimeError("Mismatched prepared identity probe bounds")
        # Keep ORDER BY unresolved so Django binds the inner alias when the
        # probe becomes a Subquery. Equal bounds fix every suffix column.
        template.query.order_by = (Length("relation"),)

        def probe(key: Mapping[str, str | int]) -> _RelationshipReferencesQuerySet[T]:
            bound = template.all()
            children: list[Any] = []
            for lookup, columns in bounds:
                fresh = copy(lookup)
                fresh.rhs = tuple(
                    len(str(key[name])) if length else key[name] for name, length in columns
                )
                children.append(fresh)
            bound.query.where.children = children
            return bound

        return probe

    def _identity_lock(
        self, example: Mapping[str, str | int]
    ) -> Callable[[Mapping[str, str | int], int | None], T | None]:
        locked = self.select_related(None).select_for_update()
        probe = locked._identity_probe(example)
        pk_name = self.model._meta.pk.attname
        by_pk = locked.filter(pk=0).order_by()[:1]._equality_probe((pk_name,))

        def read(key: Mapping[str, str | int], known_pk: int | None) -> T | None:
            if known_pk is not None:
                row = next(iter(by_pk({pk_name: known_pk})), None)
                # Only the key is remembered, never row values. A preceding
                # save hook can move/delete/recreate a later identity; fall
                # back to the complete native probe if the fresh row differs.
                # Byte-identical values imply SQL equality under any collation;
                # all other comparisons remain the database's decision.
                if row is not None and all(
                    getattr(row, name) == value for name, value in key.items()
                ):
                    return row
            return next(iter(probe(key)), None)

        return read

    def _identity_recheck(self, tuple_: RelationshipTuple) -> Q:
        return Q(**_wire_identity(tuple_))

    def _identity_rows(
        self,
        tuples: Iterable[RelationshipTuple],
        refs: Mapping[tuple[str, str], int],
        *,
        metadata: bool = True,
    ) -> Self:
        """Select bounded native identities for lock inputs, rereads and deletes."""
        keys = []
        for tuple_ in tuples:
            try:
                keys.append(self._identity_key(tuple_, refs))
            except KeyError:
                # An absent registry endpoint cannot name an existing tuple.
                continue
        if not keys:
            return self.none()
        if not connections[self.db].features.allow_sliced_subqueries_with_in:
            # Complete native equalities keep InnoDB's capture on the unique
            # keys, rather than a self-subquery that can scan and lock unrelated
            # rows. The same native key owns both layouts and every caller.
            selected_keys = Q()
            for key in keys:
                selected_keys |= Q(**key)
            return self.filter(selected_keys).order_by()
        if connections[self.db].vendor == "postgresql" and len(keys) > 1:
            # At empty estimates even PK IN (scalar probes) can scan the whole
            # outer table. Keep only the bounded native rows in this input.
            fields = ("caveat_name", "caveat_context", "expires_at") if metadata else ()
            native = self.values("id", *keys[0], *fields)
            point = cast(_RelationshipReferencesQuerySet[Any], native)._identity_probe(keys[0])
            selected = [point(key) for key in keys]
            captured = CTE(selected[0].union(*selected[1:], all=True), name="rebac_identity_rows")
            return cast(Self, with_cte(captured, select=captured.queryset()).using(self.db))
        point = cast(_RelationshipReferencesQuerySet[Any], self.values("pk"))._identity_probe(
            keys[0]
        )
        return self.filter(In(F("pk"), [models.Subquery(point(key)) for key in keys])).order_by()

    def _lock_identities(
        self, tuples: Iterable[RelationshipTuple], refs: Mapping[tuple[str, str], int]
    ) -> dict[tuple[str, ...], int]:
        from ..relationships import _binary_order, _capture

        selected = tuple(tuples)
        rows = self._identity_rows(selected, refs, metadata=False)
        if rows.query.is_empty():
            return {}
        if connections[self.db].vendor != "postgresql":
            _capture(rows, metadata=False)
            return {}
        projected = cast(Any, rows).wire_projection(identity_probes=True).annotate(id=F("id"))
        # Keep a bounded, ordered input boundary. Without the slice PostgreSQL
        # can push the locking output expression below the binary sort.
        ordered = CTE(
            projected.order_by(*_binary_order(self.db)).values("id", *WIRE_PROJECTION_FIELDS[:6])[
                : len(selected)
            ],
            name="rebac_lock_order",
        )
        inputs: models.QuerySet[Any] = models.QuerySet(
            model=self.model, query=ordered.queryset().query, using=self.db
        )
        point = (
            self.filter(pk=models.OuterRef("id"))
            .order_by("pk")
            .select_for_update(of=("self",))
            .values("pk")[:1]
        )
        locked = (
            inputs.order_by(*_binary_order(self.db))
            .annotate(_locked_identity=models.Subquery(point))
            .values("_locked_identity", *WIRE_PROJECTION_FIELDS[:6])
        )
        return {
            tuple(row[field] for field in WIRE_PROJECTION_FIELDS[:6]): row["_locked_identity"]
            for row in with_cte(ordered, select=locked)
            if row["_locked_identity"] is not None
        }

    def _matching_identities(self, tuples: Iterable[RelationshipTuple]) -> models.QuerySet[Any]:
        """Select one exact identity; the result supports delete and row locks."""
        selected = tuple(tuples)
        if len(selected) > 1:
            raise ValueError("_matching_identities accepts at most one relationship")
        if not selected:
            return self.none()
        tuple_ = selected[0]
        rows = self._identity_rows(selected, self._identity_refs(selected))
        # Atomic deletes recheck the actual wire identity in SQL.
        return rows.filter(
            models.Case(models.When(self._identity_recheck(tuple_), then=True), default=False)
        )

    def _identity_filter(self, lookups: Mapping[str, str]) -> Self:
        """Select an identity filter, using the full key when available."""
        if set(lookups) == set(WIRE_IDENTITY_FIELDS):
            return cast(
                Self,
                self._matching_identities(
                    [
                        RelationshipTuple(
                            ObjectRef(lookups["resource_type"], lookups["resource_id"]),
                            lookups["relation"],
                            SubjectRef.of(
                                lookups["subject_type"],
                                lookups["subject_id"],
                                lookups["optional_subject_relation"],
                            ),
                        )
                    ]
                ),
            )
        return self.filter(**lookups)

    def referencing(self, identities: Iterable[ObjectRef]) -> Self:
        """Select tuples naming these identities at either end; empty selects none."""

        selected = tuple(identities)
        if not selected:
            return self.none()
        return self.filter(_identity_query(selected, include_subjects=True))


class RelationshipQuerySet(_RelationshipReferencesQuerySet["Relationship"]):
    """Mode-agnostic queryset helpers for denormalized relationship rows."""

    def delete(self) -> tuple[int, dict[str, int]]:
        return _owned_tuple_delete(self)

    def bulk_create(
        self,
        objs: Iterable[Relationship],
        batch_size: int | None = None,
        ignore_conflicts: bool = False,
        update_conflicts: bool = False,
        update_fields: Collection[str] | None = None,
        unique_fields: Collection[str] | None = None,
    ) -> list[Relationship]:
        return _owned_tuple_bulk_create(
            self, objs, batch_size, ignore_conflicts, update_conflicts, update_fields, unique_fields
        )

    def update(self, **kwargs: Any) -> int:
        raise NotImplementedError(
            "Relationship queryset update() is unsupported; use delete_relationships() "
            "and write_relationships() to change tuples."
        )

    def wire_projection(self, *, identity_probes: bool = False) -> models.QuerySet[Any]:
        return cast(
            models.QuerySet[Any],
            self.annotate(subject_relation=F("optional_subject_relation")).values(
                *WIRE_PROJECTION_FIELDS
            ),
        )

    def for_resource(self, resource_type: str, resource_id: str) -> RelationshipQuerySet:
        return self.filter(resource_type=resource_type, resource_id=resource_id)

    def for_subject(
        self,
        subject_type: str,
        subject_id: str,
        optional_relation: str | None = None,
    ) -> RelationshipQuerySet:
        qs = self.filter(subject_type=subject_type, subject_id=subject_id)
        if optional_relation is not None:
            qs = qs.filter(optional_subject_relation=optional_relation)
        return qs

    def order_by_resource(self) -> RelationshipQuerySet:
        return self.order_by(
            "resource_type",
            "resource_id",
            "relation",
            "subject_type",
            "subject_id",
            "optional_subject_relation",
            "caveat_name",
        )

    def order_by_subject(self) -> RelationshipQuerySet:
        return self.order_by(
            "subject_type",
            "subject_id",
            "optional_subject_relation",
            "resource_type",
            "resource_id",
            "relation",
            "caveat_name",
        )

    def wire_values(self) -> Any:
        return self.values(*WIRE_VALUE_FIELDS)


class RelationshipManager(models.Manager.from_queryset(RelationshipQuerySet)):  # type: ignore[misc]
    """Manager exposing the public relationship-query helper surface."""

    def get_queryset(self) -> RelationshipQuerySet:
        return cast(RelationshipQuerySet, super().get_queryset())


class _CaveatedRelationship(models.Model):
    """Keep the SQL caveat identity on every supported instance write path."""

    caveat_name = models.CharField(max_length=64, blank=True, default="")
    caveat_context = models.JSONField(null=True, blank=True)
    caveat_key = models.CharField(
        max_length=64, blank=True, default="", db_default="", editable=False
    )
    _caveat_write: tuple[str, set[str] | None] | None = None

    class Meta:
        abstract = True

    def __str__(self) -> str:
        return str(self.as_tuple())

    def as_tuple(self) -> RelationshipTuple:
        """Return this stored relationship, including its caveat context and expiry."""
        # Lockable batches project registry endpoint values without a joined lock.
        values = {
            name: vars(self)[alias]
            if (alias := f"_wire_{name}") in vars(self)
            else getattr(self, name)
            for name in (*WIRE_VALUE_FIELDS, "expires_at")
        }
        values["subject_relation"] = values.pop("optional_subject_relation")
        values["caveat_context"] = self.caveat_context or {}
        return _tuple_of(values)

    def _derive_caveat_key(self) -> str:
        values: dict[str, Any] = {
            "caveat_name": self.caveat_name,
            "caveat_context": self.caveat_context,
        }
        if self._caveat_write is not None:
            using, fields = self._caveat_write
            omitted = set() if fields is None else {"caveat_name", "caveat_context"} - fields
            if omitted and self.pk is not None:
                stored = (
                    type(self)
                    ._base_manager.using(using)
                    .select_for_update()
                    .filter(pk=self.pk)
                    .values(*sorted(omitted))
                    .first()
                )
                if stored is not None:
                    values.update(stored)
        return instance_key(values["caveat_name"], values["caveat_context"])

    def save_base(
        self,
        raw: bool = False,
        force_insert: Any = False,
        force_update: bool = False,
        using: str | None = None,
        update_fields: Iterable[str] | None = None,
    ) -> None:
        using = using or router.db_for_write(type(self), instance=self)
        fields = None if update_fields is None else set(update_fields)
        caveat_fields = {"caveat_name", "caveat_context"}
        changed = fields is None or bool(fields & (caveat_fields | {"caveat_key"}))
        # A partial save may leave a dirty, excluded attribute on the instance.
        # Read that attribute's stored value under the same row lock as the save.
        with transaction.atomic(using=using, savepoint=False):
            previous = self._caveat_write
            self._caveat_write = using, fields
            try:
                if changed:
                    if fields is not None:
                        fields.add("caveat_key")
                super().save_base(raw, force_insert, force_update, using, fields)
            finally:
                self._caveat_write = previous

    def _save_table(
        self,
        raw: bool = False,
        cls: type[models.Model] | None = None,
        force_insert: Any = False,
        force_update: bool = False,
        using: str | None = None,
        update_fields: Iterable[str] | None = None,
    ) -> bool:
        # Django 6 calls this after every pre_save receiver, for both normal
        # and raw fixture saves, and before post_save. The key must be final
        # before either SQL or post_save can observe the tuple; a field hook
        # alone is insufficient because raw saves skip those hooks.
        if update_fields is None or "caveat_key" in update_fields:
            self.caveat_key = self._derive_caveat_key()
        # django-stubs omits this Django 6 model hook.
        return cast(
            bool,
            cast(Any, super())._save_table(
                raw, cls, force_insert, force_update, using, update_fields
            ),
        )


class Relationship(_CaveatedRelationship):
    """Denormalized relationship row — historical default storage shape."""

    resource_type = models.CharField(max_length=64, db_index=True)
    resource_id = models.CharField(max_length=64, db_index=True)
    relation = models.CharField(max_length=64, db_index=True)
    subject_type = models.CharField(max_length=64, db_index=True)
    subject_id = models.CharField(max_length=64, db_index=True)
    optional_subject_relation = models.CharField(max_length=64, blank=True, default="")
    expires_at = models.DateTimeField(null=True, blank=True, db_index=True)
    written_at_xid = models.BigIntegerField(default=0, db_index=True)

    objects = RelationshipManager()

    def save(self, *args: Any, **kwargs: Any) -> None:
        _owned_instance_save(
            self, lambda: super(Relationship, self).save(*args, **kwargs), kwargs.get("using")
        )

    def delete(self, *args: Any, **kwargs: Any) -> tuple[int, dict[str, int]]:
        return _owned_instance_delete(
            self, lambda: super(Relationship, self).delete(*args, **kwargs), kwargs.get("using")
        )

    class Meta(_CaveatedRelationship.Meta):
        abstract = False
        app_label = "rebac"
        verbose_name = "Relationship"
        verbose_name_plural = "Relationships"
        indexes = [
            models.Index(
                Length("relation"),
                "resource_type",
                "resource_id",
                "relation",
                "subject_type",
                "subject_id",
                "optional_subject_relation",
                name="rebac_rel_capture_idx",
            ),
            # Forward: "what subjects have <relation> on <resource>?"
            models.Index(
                fields=["resource_type", "resource_id", "relation"],
                name="rebac_rel_fwd_idx",
            ),
            # Reverse: "what resources does <subject> have <relation> on?"
            models.Index(
                fields=["subject_type", "subject_id", "relation"],
                name="rebac_rel_rev_idx",
            ),
            # Subject-set traversal (group#member -> user)
            models.Index(
                fields=["subject_type", "subject_id", "optional_subject_relation"],
                name="rebac_rel_subset_idx",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "resource_type",
                    "resource_id",
                    "relation",
                    "subject_type",
                    "subject_id",
                    "optional_subject_relation",
                ],
                name="rebac_relationship_uniq",
            ),
        ]


def _translate_read_lookup(key: str) -> str:
    head, _, tail = key.partition("__")
    suffix = ("__" + tail) if tail else ""
    translated = _REGISTRY_WIRE_FIELD_MAP.get(head)
    if translated is None:
        return key
    return f"{translated}{suffix}"


def _wire_field_head(name: str) -> str | None:
    head = name.removeprefix("-").partition("__")[0]
    if head in _REGISTRY_WIRE_FIELD_MAP:
        return head
    return None


def _raise_for_wire_field_expression(value: Any, *, surface: str) -> None:
    if isinstance(value, F):
        field = _wire_field_head(getattr(value, "name", ""))
        if field is not None:
            raise RelationshipReadError(
                f"RelationshipRegistry cannot translate wire field {field} inside "
                f"{surface} expressions. Use for_resource(), for_subject(), "
                "wire_values(), order_by_resource(), order_by_subject(), or the "
                f"registry field {_REGISTRY_WIRE_FIELD_MAP[field]!r} explicitly."
            )
        return
    get_source_expressions = getattr(value, "get_source_expressions", None)
    if callable(get_source_expressions):
        for child in cast(Iterable[Any], get_source_expressions()):
            _raise_for_wire_field_expression(child, surface=surface)


def _translate_q_object(q_object: Q, *, using: str) -> Q:
    translated = q_object.copy()
    children: list[Any] = []
    lookups = [child for child in q_object.children if isinstance(child, tuple)]
    combine = q_object.connector == Q.AND and len({key for key, _ in lookups}) == len(lookups)
    if combine and lookups:
        children.append(_translate_read_kwargs(dict(lookups), using=using))
    for child in q_object.children:
        if isinstance(child, Q):
            children.append(_translate_q_object(child, using=using))
        elif isinstance(child, tuple) and len(child) == 2 and isinstance(child[0], str):
            if not combine:
                children.append(_translate_read_kwargs(dict([child]), using=using))
        else:
            children.append(child)
    translated.children = children
    return translated


def _translate_read_args(args: tuple[Any, ...], *, using: str) -> tuple[Any, ...]:
    translated: list[Any] = []
    for arg in args:
        if isinstance(arg, Q):
            translated.append(_translate_q_object(arg, using=using))
        else:
            _raise_for_wire_field_expression(arg, surface="filter()/exclude()")
            translated.append(arg)
    return tuple(translated)


def _translate_read_kwargs(kwargs: dict[str, Any], *, using: str) -> Q:
    """Translate wire filters at their owner, keeping identity reads bounded.

    Complete type/id pairs become native FK probes. Partial exact identities
    use a scalar PK existence check instead of a join whose empty estimates
    could walk the identity table per relationship. Other lookup operators
    retain the shared wire-to-FK mapping and expression refusal.
    """
    from .resource import RebacResource

    native: dict[str, Any] = {}
    for key, value in kwargs.items():
        _raise_for_wire_field_expression(value, surface="filter()/exclude()/get()")
        native[key] = value
    condition = Q()
    for prefix in ("resource", "subject"):
        endpoint = {
            field: native[f"{prefix}_{field.removeprefix('resource_')}"]
            for field in ("resource_type", "resource_id")
            if f"{prefix}_{field.removeprefix('resource_')}" in native
        }
        if not endpoint or any(hasattr(value, "resolve_expression") for value in endpoint.values()):
            # Expressions retain the relationship query's namespace.
            continue
        for field in endpoint:
            del native[f"{prefix}_{field.removeprefix('resource_')}"]
        references = RebacResource.objects.using(using).filter(**endpoint)
        if len(endpoint) == 2:
            point = models.Subquery(references.values("pk")[:1])
            # Missing endpoints yield NULL. Make that comparison false (also
            # under exclude()/~Q), while keeping FK equality indexable.
            condition &= Q(IsNull(point, False)) & Q(**{f"{prefix}_fk_id": point})
        else:
            condition &= Q(
                models.Case(
                    models.When(
                        models.Exists(references.filter(pk=models.OuterRef(f"{prefix}_fk_id"))),
                        then=True,
                    ),
                    default=False,
                )
            )
    return condition & Q(**{_translate_read_lookup(key): value for key, value in native.items()})


def _translate_projection_fields(fields: tuple[Any, ...], *, surface: str) -> tuple[Any, ...]:
    translated: list[Any] = []
    for field in fields:
        if isinstance(field, str):
            translated.append(_translate_read_lookup(field))
        else:
            _raise_for_wire_field_expression(field, surface=surface)
            translated.append(field)
    return tuple(translated)


def _translate_ordering_fields(fields: tuple[Any, ...]) -> tuple[Any, ...]:
    translated: list[Any] = []
    for field in fields:
        if isinstance(field, str):
            if field == "?":
                translated.append(field)
                continue
            prefix = "-" if field.startswith("-") else ""
            raw = field[1:] if prefix else field
            translated.append(f"{prefix}{_translate_read_lookup(raw)}")
        else:
            _raise_for_wire_field_expression(field, surface="order_by()")
            translated.append(field)
    return tuple(translated)


def _sqlite_relation_ranges(condition: Q) -> Q:
    """Keep fixed relations indexable without tempting a partial automatic index."""
    result = condition.copy()
    children: list[Any] = []
    for child in condition.children:
        if isinstance(child, Q):
            children.append(_sqlite_relation_ranges(child))
        elif (
            isinstance(child, tuple)
            and child[0] in {"relation", "relation__exact"}
            and isinstance(child[1], str)
        ):
            # Equal endpoints select exactly the original string, using the
            # same column collation and preserving SQL's NULL behavior.
            children.append(Q(relation__gte=child[1], relation__lte=child[1]))
        else:
            children.append(child)
    result.children = children
    return result


class RelationshipRegistryQuerySet(_RelationshipReferencesQuerySet["RelationshipRegistry"]):
    """Translating QuerySet for :class:`RelationshipRegistry`.

    Rewriting the kwargs at the QuerySet level (rather than only on the
    manager) means chained calls like
    ``RelationshipRegistry.objects.filter(...).exclude(...)`` translate at
    every step — not just the first. The manager's ``get_queryset()``
    returns this class so the rewrite is in scope for the whole chain.
    """

    def frontier_fields(self, *, upper_bound: bool) -> tuple[str, ...]:
        wire = super().frontier_fields(upper_bound=upper_bound)
        if upper_bound or connections[self.db].vendor == "postgresql":
            return (*wire, "resource_fk_id")
        return wire

    def _read_projection(
        self, condition: Q | None = None, *, identity_probes: bool = False
    ) -> models.QuerySet[Any]:
        # Join each unknown endpoint once. A positive typed point probe already
        # establishes its endpoint: projecting those values avoids a redundant
        # join and its planning cost. Recursive seeds/steps and caveat candidates
        # request bounded identity probes, including at empty-table estimates.
        identities: dict[str, BaseExpression | F] = {}
        if condition is not None:
            condition = self._native_endpoints(
                condition,
                identities=identities if connections[self.db].vendor == "postgresql" else None,
            )
        if connections[self.db].vendor == "postgresql" and (
            identity_probes or "resource_id" in identities
        ):
            # A typed resource point must not scan every unknown subject at
            # cold estimates. Keep its known endpoint values and bound the
            # remaining metadata reads, as for recursive seeds.
            for name, probe in self._wire_identity_probes().items():
                identities.setdefault(name, probe)
        rows = self._wire_projection(**identities).values(*WIRE_PROJECTION_FIELDS)
        return rows.filter(condition) if condition is not None else rows

    def _native_endpoints(
        self,
        condition: Q,
        *,
        recheck: bool = False,
        identities: dict[str, BaseExpression | F] | None = None,
    ) -> Q:
        """Replace constant wire endpoints with complete typed identity probes.

        Each probe's WHERE implies both wire equalities: they compare the same
        RebacResource columns and collations. ``rebac_resource_uniq`` makes the
        single-row probe complete. Other predicates, including disjunctions
        and negation, keep their scope.
        """
        from .resource import RebacResource

        recheck = recheck or condition.negated or condition.connector != Q.AND
        result = condition.copy()
        result.children = [
            self._native_endpoints(child, recheck=recheck, identities=identities)
            if isinstance(child, Q)
            else child
            for child in condition.children
        ]
        if condition.negated or condition.connector != Q.AND:
            return result
        fields = {child[0]: child[1] for child in condition.children if isinstance(child, tuple)}
        for prefix in ("resource", "subject"):
            names = {f"{prefix}_type", f"{prefix}_id"}
            type_, id_ = fields.get(f"{prefix}_type"), fields.get(f"{prefix}_id")
            constant_id = isinstance(id_, str) or (
                isinstance(id_, BaseExpression)
                and not id_.contains_column_references
                and not id_.contains_subquery
            )
            if isinstance(type_, str) and constant_id:
                point = (
                    RebacResource.objects.using(self.db)
                    .filter(resource_type=type_, resource_id=id_)
                    .values("pk")[:1]
                )
                if (
                    not recheck
                    and sum(
                        isinstance(child, tuple) and child[0] in names for child in result.children
                    )
                    == 2
                ):
                    result.children = [
                        child
                        for child in result.children
                        if not (isinstance(child, tuple) and child[0] in names)
                    ]
                    if identities is not None:
                        identities[f"{prefix}_type"] = models.Value(type_)
                        identities[f"{prefix}_id"] = (
                            models.Value(id_) if isinstance(id_, str) else cast(BaseExpression, id_)
                        )
                result &= Q(**{f"{prefix}_fk_id": models.Subquery(point)})
        return result

    _identity_arity = 4

    def _identity_refs(self, tuples: Iterable[RelationshipTuple]) -> dict[tuple[str, str], int]:
        from .resource import RebacResource

        return RebacResource.resolve_refs_bulk(
            (
                pair
                for tuple_ in tuples
                for pair in (
                    (tuple_.resource.resource_type, tuple_.resource.resource_id),
                    (tuple_.subject.subject_type, tuple_.subject.subject_id),
                )
            ),
            using=self.db,
        )

    def _identity_key(
        self, tuple_: RelationshipTuple, refs: Mapping[tuple[str, str], int]
    ) -> dict[str, str | int]:
        return {
            "resource_fk_id": refs[(tuple_.resource.resource_type, tuple_.resource.resource_id)],
            "relation": tuple_.relation,
            "subject_fk_id": refs[(tuple_.subject.subject_type, tuple_.subject.subject_id)],
            "optional_subject_relation": tuple_.subject.optional_relation,
        }

    def _identity_recheck(self, tuple_: RelationshipTuple) -> Q:
        from .resource import RebacResource

        return Q(
            models.Exists(
                RebacResource.objects.using(self.db).filter(
                    pk=models.OuterRef("resource_fk_id"),
                    resource_type=tuple_.resource.resource_type,
                    resource_id=tuple_.resource.resource_id,
                )
            ),
            models.Exists(
                RebacResource.objects.using(self.db).filter(
                    pk=models.OuterRef("subject_fk_id"),
                    resource_type=tuple_.subject.subject_type,
                    resource_id=tuple_.subject.subject_id,
                )
            ),
            relation=tuple_.relation,
            optional_subject_relation=tuple_.subject.optional_relation,
        )

    def referencing(self, identities: Iterable[ObjectRef]) -> Self:
        from .resource import RebacResource

        keys = [
            models.Subquery(
                _unique_probe(
                    RebacResource.objects.using(self.db)
                    .filter(resource_type=identity.resource_type, resource_id=identity.resource_id)
                    .values("pk")
                )
            )
            for identity in sorted(set(identities), key=str)
        ]
        return cast(
            Self, self.filter(Q(In(F("resource_fk_id"), keys)) | Q(In(F("subject_fk_id"), keys)))
        )

    def delete(self) -> tuple[int, dict[str, int]]:
        return _owned_tuple_delete(self)

    def bulk_create(
        self,
        objs: Iterable[RelationshipRegistry],
        batch_size: int | None = None,
        ignore_conflicts: bool = False,
        update_conflicts: bool = False,
        update_fields: Collection[str] | None = None,
        unique_fields: Collection[str] | None = None,
    ) -> list[RelationshipRegistry]:
        return _owned_tuple_bulk_create(
            self, objs, batch_size, ignore_conflicts, update_conflicts, update_fields, unique_fields
        )

    def update(self, **kwargs: Any) -> int:
        raise NotImplementedError(
            "Relationship queryset update() is unsupported; use delete_relationships() "
            "and write_relationships() to change tuples."
        )

    def wire_projection(self, *, identity_probes: bool = False) -> models.QuerySet[Any]:
        if not identity_probes:
            return self._wire_projection().values(*WIRE_PROJECTION_FIELDS)
        return self._wire_projection(**self._wire_identity_probes()).values(*WIRE_PROJECTION_FIELDS)

    def _wire_identity_probes(self) -> dict[str, models.Subquery]:
        from .resource import RebacResource

        # Candidate caveats can name many unrelated resource/subject types in
        # one disjunction. At empty estimates ordinary joins may repeatedly scan
        # both identity tables. Scalar PK lookups bound each metadata read; the
        # recursive entering-edge path retains its indexed joins instead.
        return {
            name: models.Subquery(
                RebacResource.objects.using(self.db)
                .filter(pk=models.OuterRef(f"{path.split('__')[0]}_id"))
                .values(path.split("__")[1])
            )
            for name, path in _REGISTRY_WIRE_FIELD_MAP.items()
        }

    def _wire_projection(self, **identities: BaseExpression | F) -> models.QuerySet[Any]:
        # Unspecified identities use the shared FK mapping. The internal
        # projection is plain: its wire aliases are now real annotations, and later
        # derivation F()/OuterRef() expressions must not hit the public wire
        # translator's intentional rejection of wire-field expressions.
        projected = self.annotate(
            **{
                name: identities.get(name, F(path))
                for name, path in _REGISTRY_WIRE_FIELD_MAP.items()
            },
            subject_relation=F("optional_subject_relation"),
        )
        return models.QuerySet(
            model=self.model,
            query=projected.query,
            using=self.db,
            hints=getattr(self, "_hints", None),
        )

    def _wire_entering(
        self,
        frontier: CTE,
        edges: Q,
        *,
        upper_bound: bool,
        component: frozenset[tuple[str, str]],
    ) -> models.QuerySet[Any]:
        """Project entering sets through the registry's native frontier identity."""
        if not upper_bound and connections[self.db].vendor != "postgresql":
            return super()._wire_entering(
                frontier, edges, upper_bound=upper_bound, component=component
            )
        type_ = models.ExpressionWrapper(
            frontier.col.resource_type, output_field=models.CharField()
        )
        id_ = models.ExpressionWrapper(frontier.col.resource_id, output_field=models.CharField())
        resource_fields: dict[str, BaseExpression | F] = {
            name: F(path)
            for name, path in _REGISTRY_WIRE_FIELD_MAP.items()
            if name.startswith("resource_")
        }
        if connections[self.db].vendor == "postgresql":
            # At empty estimates even the unfiltered resource join may become
            # a full identity-table scan per entering edge. Its scalar PK read
            # cannot be reordered ahead of the native frontier probe.
            resource_fields.update(
                (name, probe)
                for name, probe in self._wire_identity_probes().items()
                if name in resource_fields
            )
        # The joined foreign keys identify the same RebacResource row, so the
        # subject's wire identity is already available from the frontier.
        # Planner fence: keep the resource-type test dependent on the frontier.
        # Without it, cold estimates can put a broad registry type scan inside
        # each hop. The FK equality is already guaranteed by the entering join;
        # relation and subject-relation predicates remain ordinary index terms.
        resource_type = models.Case(
            models.When(
                subject_fk_id=frontier.col.resource_fk_id,
                then=resource_fields["resource_type"],
            ),
            output_field=models.CharField(),
        )
        incoming = self._wire_projection(
            resource_type=resource_type,
            resource_id=resource_fields["resource_id"],
            subject_type=type_,
            subject_id=id_,
        )
        if connections[self.db].vendor in {"sqlite", "postgresql"}:
            # Empty estimates can drive each hop from the expiry index's large
            # NULL range. Fence only that liveness check, retaining the native
            # subject/relation index conditions that bound incoming fan-in.
            expiry = models.Case(
                models.When(subject_fk_id=frontier.col.resource_fk_id, then=F("expires_at")),
                output_field=models.DateTimeField(),
            )
            # Django replaces F expressions here; its stubs only admit tree nodes.
            edges = cast(Any, edges).replace_expressions({F("expires_at"): expiry})
        if connections[self.db].vendor == "sqlite":
            # In an embedded listing SQLite otherwise builds a partial index
            # on relation/caveat/qualifier, omitting the frontier's subject key.
            # Equal relation bounds keep the existing composite index usable.
            edges = _sqlite_relation_ranges(edges)
        step = frontier.join(
            incoming,
            subject_fk_id=frontier.col.resource_fk_id,
            subject_relation=frontier.col.relation,
        ).filter(edges)
        if len(component) == 1:
            step = step.annotate(resource_type=type_).filter(resource_type=min(component)[0])
        else:
            # The fence belongs to eligibility, not the returned identity. Keep
            # the column's varchar length for PostgreSQL's recursive UNION;
            # CASE drops that type modifier even though its values are exact.
            step = step.annotate(resource_type=resource_fields["resource_type"])
        return cast(
            models.QuerySet[Any],
            step.order_by().values(*self.frontier_fields(upper_bound=upper_bound)),
        )

    def filter(self, *args: Any, **kwargs: Any) -> RelationshipRegistryQuerySet:
        return super().filter(
            *_translate_read_args(args, using=self.db),
            _translate_read_kwargs(kwargs, using=self.db),
        )

    def exclude(self, *args: Any, **kwargs: Any) -> RelationshipRegistryQuerySet:
        return super().exclude(
            *_translate_read_args(args, using=self.db),
            _translate_read_kwargs(kwargs, using=self.db),
        )

    def get(self, *args: Any, **kwargs: Any) -> Any:
        return super().get(
            *_translate_read_args(args, using=self.db),
            _translate_read_kwargs(kwargs, using=self.db),
        )

    def values(
        self, *fields: Any, **expressions: Any
    ) -> models.QuerySet[RelationshipRegistry, dict[str, Any]]:
        aliases: dict[str, Any] = {}
        translated_fields: list[Any] = []
        for field in fields:
            if isinstance(field, str) and field in _REGISTRY_WIRE_FIELD_MAP:
                aliases[field] = F(_REGISTRY_WIRE_FIELD_MAP[field])
            elif isinstance(field, str):
                translated_fields.append(_translate_read_lookup(field))
            else:
                _raise_for_wire_field_expression(field, surface="values()")
                translated_fields.append(field)
        for value in expressions.values():
            _raise_for_wire_field_expression(value, surface="values()")
        return super().values(*translated_fields, **{**aliases, **expressions})

    def values_list(
        self, *fields: Any, **kwargs: Any
    ) -> models.QuerySet[RelationshipRegistry, Any]:
        return super().values_list(
            *_translate_projection_fields(fields, surface="values_list()"),
            **kwargs,
        )

    def order_by(self, *field_names: Any) -> RelationshipRegistryQuerySet:
        return super().order_by(*_translate_ordering_fields(field_names))

    def annotate(self, *args: Any, **kwargs: Any) -> RelationshipRegistryQuerySet:
        for value in (*args, *kwargs.values()):
            _raise_for_wire_field_expression(value, surface="annotate()")
        return super().annotate(*args, **kwargs)

    def for_resource(self, resource_type: str, resource_id: str) -> RelationshipRegistryQuerySet:
        return self._identity_filter({"resource_type": resource_type, "resource_id": resource_id})

    def for_subject(
        self,
        subject_type: str,
        subject_id: str,
        optional_relation: str | None = None,
    ) -> RelationshipRegistryQuerySet:
        qs = self.filter(**{"subject_type": subject_type, "subject_id": subject_id})
        if optional_relation is not None:
            qs = qs.filter(optional_subject_relation=optional_relation)
        return qs

    def order_by_resource(self) -> RelationshipRegistryQuerySet:
        return self.order_by(
            "resource_fk__resource_type",
            "resource_fk__resource_id",
            "relation",
            "subject_fk__resource_type",
            "subject_fk__resource_id",
            "optional_subject_relation",
            "caveat_name",
        )

    def order_by_subject(self) -> RelationshipRegistryQuerySet:
        return self.order_by(
            "subject_fk__resource_type",
            "subject_fk__resource_id",
            "optional_subject_relation",
            "resource_fk__resource_type",
            "resource_fk__resource_id",
            "relation",
            "caveat_name",
        )

    def wire_values(self) -> list[dict[str, Any]]:
        return [
            {
                "resource_type": row["resource_fk__resource_type"],
                "resource_id": row["resource_fk__resource_id"],
                "relation": row["relation"],
                "subject_type": row["subject_fk__resource_type"],
                "subject_id": row["subject_fk__resource_id"],
                "optional_subject_relation": row["optional_subject_relation"],
                "caveat_name": row["caveat_name"],
            }
            for row in self.values(
                "resource_fk__resource_type",
                "resource_fk__resource_id",
                "relation",
                "subject_fk__resource_type",
                "subject_fk__resource_id",
                "optional_subject_relation",
                "caveat_name",
            )
        ]


def _owned_tuple_bulk_create[T: Relationship | RelationshipRegistry](
    rows: models.QuerySet[T],
    objs: Iterable[T],
    batch_size: int | None,
    ignore_conflicts: bool,
    update_conflicts: bool,
    update_fields: Collection[str] | None,
    unique_fields: Collection[str] | None,
) -> list[T]:
    from .._storage import guard_relationship_write
    from ..backends.local import mark_relationships_changed

    candidates = list(objs)
    if not candidates:
        return []
    cast(Any, rows)._for_write = True
    guard_relationship_write(rows.db, rows.model)
    if update_conflicts:
        constraint = (
            {"resource_fk", "relation", "subject_fk", "optional_subject_relation"}
            if rows.model is RelationshipRegistry
            else set(WIRE_VALUE_FIELDS) - {"caveat_name"}
        )
        if set(unique_fields or ()) != constraint or not set(update_fields or ()) <= {
            "caveat_name",
            "caveat_context",
            "expires_at",
            "written_at_xid",
        }:
            raise ValueError(
                "Relationship upserts may update tuple metadata only, using the tuple unique constraint"
            )
        if update_fields and {"caveat_name", "caveat_context"} & set(update_fields):
            update_fields = [*update_fields, "caveat_key"]
    for row in candidates:
        row.caveat_key = instance_key(row.caveat_name, row.caveat_context)
    with transaction.atomic(using=rows.db):
        result = models.QuerySet.bulk_create(
            rows,
            candidates,
            batch_size,
            ignore_conflicts,
            update_conflicts,
            update_fields,
            unique_fields,
        )
    mark_relationships_changed()
    return result


def _owned_tuple_delete(
    rows: RelationshipQuerySet | RelationshipRegistryQuerySet,
) -> tuple[int, dict[str, int]]:
    """Delete tuple rows and invalidate the decisions that read them."""
    from ..backends.local import mark_relationships_changed

    owned_rows: Any = cast(Any, rows)._chain()
    owned_rows._for_write = True
    with transaction.atomic(using=owned_rows.db):
        result = models.QuerySet.delete(owned_rows)
    if result[0]:
        mark_relationships_changed()
    return result


class RelationshipRegistryManager(models.Manager.from_queryset(RelationshipRegistryQuerySet)):  # type: ignore[misc]
    """Translating manager for :class:`RelationshipRegistry`.

    Accepts the same ``(resource_type, resource_id, subject_type, subject_id)``
    string kwargs as :class:`Relationship` and upserts the corresponding
    :class:`RebacResource` rows transparently. The translation lives on
    the manager — engine code can keep building filter querysets the way
    it already does.

    Translation policy:

    - ``create()`` upserts both ``resource_fk`` and ``subject_fk`` and
      writes one row. Two extra SELECTs + one INSERT in the common path,
      all in one transaction.
    - ``get_or_create()`` / ``update_or_create()`` perform the same upsert
      then defer to the parent.
    - ``filter()`` / ``get()`` / ``exclude()`` translate string kwargs
      into FK-side lookups via :func:`_translate_read_kwargs`. Lookups
      for resources not in the registry collapse to "no match" — reads
      never create ``RebacResource`` rows.
    """

    def _translate_write_kwargs(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        """Upsert ``RebacResource`` rows for any (type, id) pair in kwargs."""
        from .._storage import guard_relationship_write

        guard_relationship_write(self._db or router.db_for_write(self.model), self.model)
        from .resource import RebacResource

        rt = kwargs.pop("resource_type", None)
        rid = kwargs.pop("resource_id", None)
        if rt is not None and rid is not None:
            kwargs["resource_fk"] = RebacResource.upsert_ref(rt, rid)
        elif rt is not None or rid is not None:
            raise ValueError(
                "RelationshipRegistry write needs both resource_type and resource_id "
                f"(got resource_type={rt!r}, resource_id={rid!r})"
            )
        st = kwargs.pop("subject_type", None)
        sid = kwargs.pop("subject_id", None)
        if st is not None and sid is not None:
            kwargs["subject_fk"] = RebacResource.upsert_ref(st, sid)
        elif st is not None or sid is not None:
            raise ValueError(
                "RelationshipRegistry write needs both subject_type and subject_id "
                f"(got subject_type={st!r}, subject_id={sid!r})"
            )
        return kwargs

    def get_queryset(self) -> RelationshipRegistryQuerySet:
        # Eager-join the FK rows. Engine code reads ``row.resource_type``
        # / ``row.subject_id`` per-row, so without select_related the
        # per-row property accessors would issue N queries.
        qs: RelationshipRegistryQuerySet = super().get_queryset()  # pyright: ignore[reportAssignmentType]
        return qs.select_related("resource_fk", "subject_fk")

    def create(self, **kwargs: Any) -> RelationshipRegistry:
        obj: RelationshipRegistry = super().create(**self._translate_write_kwargs(kwargs))
        return obj

    def get_or_create(
        self,
        defaults: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> tuple[RelationshipRegistry, bool]:
        kwargs = self._translate_write_kwargs(kwargs)
        result: tuple[RelationshipRegistry, bool] = super().get_or_create(
            defaults=defaults, **kwargs
        )
        return result

    def update_or_create(
        self,
        defaults: Mapping[str, Any] | None = None,
        create_defaults: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> tuple[RelationshipRegistry, bool]:
        kwargs = self._translate_write_kwargs(kwargs)
        result: tuple[RelationshipRegistry, bool] = super().update_or_create(
            defaults=defaults, create_defaults=create_defaults, **kwargs
        )
        return result


class RelationshipRegistry(_CaveatedRelationship):
    """Registry-mode relationship row.

    Same wire-shape as :class:`Relationship` but ``resource_*`` and
    ``subject_*`` collapse into two integer FKs pointing at
    :class:`rebac.models.RebacResource`. Reads of the denormalized string
    columns are proxied through ``resource_fk`` / ``subject_fk`` via the
    property accessors below.

    Writes via the public manager (``RelationshipRegistry.objects.create(
    resource_type='...', resource_id='...', ...)``) upsert the
    ``RebacResource`` rows transparently — callers see no shape change.
    """

    resource_fk = models.ForeignKey(
        "rebac.RebacResource",
        on_delete=models.CASCADE,
        related_name="+",
        db_column="resource_fk_id",
    )
    relation = models.CharField(max_length=64)
    subject_fk = models.ForeignKey(
        "rebac.RebacResource",
        on_delete=models.CASCADE,
        related_name="+",
        db_column="subject_fk_id",
    )
    optional_subject_relation = models.CharField(max_length=64, blank=True, default="")
    expires_at = models.DateTimeField(null=True, blank=True, db_index=True)
    written_at_xid = models.BigIntegerField(default=0, db_index=True)

    objects = RelationshipRegistryManager()

    def save(self, *args: Any, **kwargs: Any) -> None:
        _owned_instance_save(
            self,
            lambda: super(RelationshipRegistry, self).save(*args, **kwargs),
            kwargs.get("using"),
        )

    def delete(self, *args: Any, **kwargs: Any) -> tuple[int, dict[str, int]]:
        return _owned_instance_delete(
            self,
            lambda: super(RelationshipRegistry, self).delete(*args, **kwargs),
            kwargs.get("using"),
        )

    class Meta(_CaveatedRelationship.Meta):
        abstract = False
        app_label = "rebac"
        verbose_name = "Relationship (registry)"
        verbose_name_plural = "Relationships (registry)"
        indexes = [
            models.Index(
                Length("relation"),
                "resource_fk",
                "relation",
                "subject_fk",
                "optional_subject_relation",
                name="rebac_reg_rel_capture_idx",
            ),
            # Forward / reverse / subject-set parallels of the denormalized
            # indexes. Smaller endpoint keys do not imply lower query costs;
            # registry is deprecated and removed in 1.0.
            models.Index(
                fields=["resource_fk", "relation"],
                name="rebac_reg_rel_fwd_idx",
            ),
            models.Index(
                fields=["subject_fk", "relation"],
                name="rebac_reg_rel_rev_idx",
            ),
            models.Index(
                fields=["subject_fk", "optional_subject_relation"],
                name="rebac_reg_rel_subset_idx",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "resource_fk",
                    "relation",
                    "subject_fk",
                    "optional_subject_relation",
                ],
                name="rebac_relationship_reg_uniq",
            ),
        ]

    # Wire-shape accessors. Mirror :class:`Relationship`'s public attribute
    # surface so that engine code reading ``row.resource_type`` /
    # ``row.subject_id`` works in both modes without branching. The
    # accessors hit the joined FK row, so the manager's default queryset
    # eagerly ``select_related``s both to avoid N+1.
    @property
    def resource_type(self) -> str:
        return self.resource_fk.resource_type

    @property
    def resource_id(self) -> str:
        return self.resource_fk.resource_id

    @property
    def subject_type(self) -> str:
        return self.subject_fk.resource_type

    @property
    def subject_id(self) -> str:
        return self.subject_fk.resource_id


def relationship_layout() -> Literal["denormalized", "registry"]:
    """The configured storage layout, shared with active_relationship_model()."""
    return "registry" if app_settings.REBAC_LOCAL_BACKEND_STORAGE == "registry" else "denormalized"


def active_relationship_model() -> type[Relationship] | type[RelationshipRegistry]:
    """Return the relationship model selected by ``REBAC_LOCAL_BACKEND_STORAGE``.

    Engine code (``LocalBackend``, ``rebac.relationships``,
    ``rebac.roles``-via-Relationship.objects) routes every read/write
    through this helper so the storage mode flip is a settings change, not
    a code change. External consumers that import ``Relationship`` or
    ``RelationshipRegistry`` by name keep working unchanged in their
    respective modes.

    The return type is a union of the two concrete model classes (not
    ``type[Model]``) so call sites can reach ``.objects`` without losing
    the manager type — both classes expose the same Django-default
    ``Manager`` plus, in the registry case, the extra translation
    helpers defined on ``RelationshipRegistryManager``.
    """
    if relationship_layout() == "registry":
        return RelationshipRegistry
    return Relationship
