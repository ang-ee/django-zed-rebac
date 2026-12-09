"""Transactional Django write owners for the five policy tables."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, cast

from django.db import models, router
from django.db.models.base import ModelBase

from ..audit import audit_enabled
from ..errors import SchemaError
from .generation import SchemaGeneration, schema_write_atomic

if TYPE_CHECKING:
    from .overrides import SchemaOverride
    from .policy_reach import PolicyWriteReport

_owners: ContextVar[dict[str, bool] | None] = ContextVar("rebac_schema_owners", default=None)


class PolicyWriteRefused(SchemaError):
    """An owned write failed a before/after policy protection."""


def schema_audit_decision(using: str) -> bool:
    """Use the policy owner's decision when a collector prepares an override audit."""
    return audit_enabled((_owners.get() or {}).get(using))


def _stored_policy_errors(using: str) -> tuple[list[str], list[str]] | None:
    """Built-in collisions and compile errors; ``None`` when the policy cannot load.

    Only the policy's own rules are checked: its structure and the shape of
    its recursion.  Whether its backings resolve against the current models
    is a system check (``rebac.E009``), not a condition of writing a row, so a
    stored policy can be repaired while it disagrees with the models.
    """
    from ..backends.local import LocalBackend
    from ..compile.program import CompileProgram
    from ..composition import compose_tagged, split_stale_overrides
    from ..schema.parser import builtin_relation_errors

    try:
        loaded = LocalBackend()._load_schema_from_db(using)
    except SchemaError:
        return None
    baseline = getattr(loaded, "baseline", loaded[0])
    overrides, _stale = split_stale_overrides(baseline, list(getattr(loaded, "overrides", ())))
    builtin_errors: list[str] = []
    try:
        schema = compose_tagged(baseline, overrides).schema
        builtin_errors = builtin_relation_errors(schema)
        CompileProgram.build(schema)
    except SchemaError as exc:
        return builtin_errors, [str(exc)]
    return builtin_errors, []


@contextmanager
def schema_index_write(
    using: str,
    *,
    audit_target: str = "policy",
    publish: bool = False,
    auditing: bool | None = None,
    allow_stale_overrides: bool = False,
    report: PolicyWriteReport | None = None,
) -> Iterator[bool]:
    """One transaction that owns policy writes on ``using``.

    Policy writers serialize on the generation row.  When the outermost owner
    exits, the composed policy is validated under that lock, so two changes
    that are each valid cannot combine into a refused one.  A policy that was
    already unable to load or compile when the owner started is being repaired
    and is not validated again. Legacy built-in collisions do not disable compile
    validation, and a write cannot introduce another collision.
    """
    owners = _owners.get() or {}
    if using in owners:
        with schema_write_atomic(using):
            yield owners[using]
        return
    from django.utils import timezone

    from .policy_reach import PolicyState, PolicyWriteReport
    from .policy_subjects import removed_subject_errors

    auditing = audit_enabled(auditing)
    report = report if report is not None else PolicyWriteReport()
    with schema_write_atomic(using):
        SchemaGeneration.objects.lock(using)
        before = SchemaGeneration.objects.revision(using)
        at = timezone.now()
        restrictions = PolicyState.read(using, at=at)
        report.before_stale = sum(restrictions.active(row) for row in restrictions.stale)
        before_errors = _stored_policy_errors(using)
        token = _owners.set({**owners, using: auditing})
        try:
            yield auditing
        finally:
            _owners.reset(token)
        resulting = PolicyState.read(using, at=at)
        if errors := removed_subject_errors(restrictions.stored, resulting.stored, using, at=at):
            raise PolicyWriteRefused("; ".join(errors))
        restrictions.compare(resulting, report)
        if report.uninspectable and not allow_stale_overrides:
            raise PolicyWriteRefused(
                "Cannot inspect restriction reach: "
                + "; ".join(report.uninspectable)
                + ". Confirm repair with schema_changes(allow_stale_overrides=True)."
            )
        if report.lost and not allow_stale_overrides:
            losses = ", ".join(f"{pk}: {type_}#{name}" for pk, type_, name in report.lost)
            raise PolicyWriteRefused(
                f"Policy write would newly strand restrictive override(s) {losses}; "
                "all changes rolled back. Update them first or explicitly confirm "
                "with schema_changes(allow_stale_overrides=True)."
            )
        if (
            before_errors is not None
            and not before_errors[1]
            and SchemaGeneration.objects.revision(using) != before
        ):
            after_errors = _stored_policy_errors(using)
            if after_errors is None:
                # Raise the reader's own account of what is wrong.
                from ..backends.local import LocalBackend

                LocalBackend()._load_schema_from_db(using)
            elif errors := after_errors[1] + sorted(set(after_errors[0]) - set(before_errors[0])):
                raise SchemaError("; ".join(errors))

        changed = auditing and SchemaGeneration.objects.revision(using) != before
        if publish:
            SchemaGeneration.objects.advance(using=using)
        if changed:
            after = SchemaGeneration.objects.revision(using)
            from ..actors import current_actor
            from ..audit import emit
            from .audit import PermissionAuditEvent

            actor = current_actor()
            emit(
                PermissionAuditEvent.KIND_SCHEMA_SYNC,
                actor=actor,
                origin=actor,
                target_repr=audit_target,
                before={"revision": before},
                after={"revision": after},
                defer_to_commit=False,
                using=using,
                _auditing=auditing,
            )


@contextmanager
def schema_changes(
    using: str | None = None, *, allow_stale_overrides: bool = False
) -> Iterator[None]:
    """Group stored-schema writes into one transaction and one validation.

    The block is one transaction on ``using`` (the relationship write alias by
    default) and holds the policy lock until it exits; an exception rolls the
    writes back.  The composed policy is validated once, when the block exits.
    Blocks nest: an inner one joins the outer one.
    """
    from . import active_relationship_model

    alias = using or router.db_for_write(active_relationship_model())
    with schema_index_write(alias, allow_stale_overrides=allow_stale_overrides):
        yield


def _validate_override_rows(using: str, rows: Iterable[SchemaOverride]) -> None:
    """Reject invalid new arms while allowing old stale arms to be ignored on reads."""
    from django.utils import timezone

    from ..backends.local import LocalBackend
    from ..composition import compose, split_stale_overrides

    now = timezone.now()
    active = [row for row in rows if row.expires_at is None or row.expires_at > now]
    if not active:
        return
    baseline, _deadline = LocalBackend()._load_schema_from_db(using, overrides=())
    valid, stale = split_stale_overrides(baseline, active)
    if stale:
        ids = ", ".join(str(row.pk) for row in stale)
        raise SchemaError(
            f"Override(s) {ids} cannot apply: missing target row or undefined local expression name."
        )
    compose(baseline, valid)


class SchemaQuerySet[T: models.Model](models.QuerySet[T]):
    def update(self, **kwargs: Any) -> int:
        self._for_write = True
        with schema_index_write(self.db) as auditing:
            # Policy metadata is schema-sized. Pin PKs before UPDATE changes
            # the caller's predicate (e.g. renaming a definition).
            pks = tuple(self.order_by().values_list("pk", flat=True))
            from .overrides import SchemaOverride

            previous = (
                {
                    row.pk: row._audit_payload()
                    for row in cast(
                        "Iterable[SchemaOverride]",
                        self.model._base_manager.using(self.db).filter(pk__in=pks),
                    )
                }
                if auditing and issubclass(self.model, SchemaOverride)
                else {}
            )
            count = super().update(**kwargs)
            if count:
                from .overrides import SchemaOverride

                if issubclass(self.model, SchemaOverride):
                    _validate_override_rows(
                        self.db,
                        self.model._base_manager.using(self.db).filter(pk__in=pks),
                    )
                    from ..backends import reset_backend

                    reset_backend()
                    if auditing:
                        for row in cast(
                            "Iterable[SchemaOverride]",
                            self.model._base_manager.using(self.db).filter(pk__in=pks),
                        ):
                            row._audit_change(
                                updated=True,
                                before=previous[row.pk],
                                using=self.db,
                                auditing=auditing,
                            )
                SchemaGeneration.objects.advance(using=self.db)
            return count

    def bulk_create(
        self,
        objs: Iterable[T],
        batch_size: int | None = None,
        ignore_conflicts: bool = False,
        update_conflicts: bool = False,
        update_fields: Collection[str] | None = None,
        unique_fields: Collection[str] | None = None,
    ) -> list[T]:
        if ignore_conflicts or update_conflicts:
            raise ValueError("Schema bulk_create does not support conflict handling.")
        self._for_write = True
        with schema_index_write(self.db) as auditing:
            rows = super().bulk_create(
                objs, batch_size, ignore_conflicts, update_conflicts, update_fields, unique_fields
            )
            if rows:
                from .overrides import SchemaOverride

                if issubclass(self.model, SchemaOverride):
                    _validate_override_rows(self.db, cast("list[SchemaOverride]", rows))
                for row in rows:
                    cast("SchemaRow", row)._write_effects(created=True, auditing=auditing)
                SchemaGeneration.objects.advance(using=self.db)
            return rows

    def bulk_update(
        self, objs: Iterable[T], fields: Iterable[str], batch_size: int | None = None
    ) -> int:
        self._for_write = True
        # update() publishes each batch; the outer owner validates once.
        with schema_index_write(self.db):
            return super().bulk_update(objs, fields, batch_size=batch_size)

    def delete(self) -> tuple[int, dict[str, int]]:
        self._for_write = True
        with schema_index_write(self.db) as auditing:
            from .overrides import SchemaOverride

            audit_rows = []
            if auditing and issubclass(self.model, SchemaOverride):
                for values in self.values(
                    "kind",
                    "expression",
                    "reason",
                    "target_pk",
                    "target_ct_id",
                    "created_by_id",
                    "expires_at",
                    "target_ct__app_label",
                    "target_ct__model",
                ):
                    target = f"{values['kind']}:{values.pop('target_ct__app_label')}.{values.pop('target_ct__model')}/{values['target_pk']}"
                    row = SchemaOverride(**values)
                    row._state.db = self.db
                    row._audit_target = target
                    audit_rows.append(row)
            result = super().delete()
            for row in audit_rows:
                row._write_effects(deleted=True, auditing=auditing)
            if result[0]:
                if not audit_rows and issubclass(self.model, SchemaOverride):
                    from ..backends import reset_backend

                    reset_backend()
                SchemaGeneration.objects.advance(using=self.db)
            return result


class SchemaRow(models.Model):
    objects = SchemaQuerySet.as_manager()

    class Meta:
        abstract = True
        base_manager_name = "objects"

    def _write_effects(
        self, *, created: bool = False, deleted: bool = False, auditing: bool
    ) -> None:
        """Model-owned side effects; overrides add backend reset and audit."""

    def save_base(
        self,
        raw: bool = False,
        force_insert: bool | tuple[ModelBase, ...] = False,
        force_update: bool = False,
        using: str | None = None,
        update_fields: Iterable[str] | None = None,
    ) -> None:
        alias = using or router.db_for_write(type(self), instance=self)
        with schema_index_write(alias) as auditing:
            from .overrides import SchemaOverride

            previous = None
            if auditing and isinstance(self, SchemaOverride) and self.pk is not None:
                stored = type(self).objects.using(alias).filter(pk=self.pk).first()
                if stored is not None:
                    previous = stored._audit_payload()
            adding = self._state.adding
            super().save_base(raw, force_insert, force_update, alias, update_fields)
            if not raw:
                if isinstance(self, SchemaOverride):
                    stored = type(self).objects.using(alias).get(pk=self.pk)
                    _validate_override_rows(alias, [stored])
                    stored._audit_change(
                        created=previous is None,
                        updated=previous is not None,
                        before=previous,
                        using=alias,
                        auditing=auditing,
                    )
                else:
                    self._write_effects(created=adding, auditing=auditing)
            SchemaGeneration.objects.advance(using=alias)

    def delete(
        self, using: str | None = None, keep_parents: bool = False
    ) -> tuple[int, dict[str, int]]:
        alias = using or router.db_for_write(type(self), instance=self)
        with schema_index_write(alias) as auditing:
            result = super().delete(using=alias, keep_parents=keep_parents)
            if result[0]:
                self._write_effects(deleted=True, auditing=auditing)
                SchemaGeneration.objects.advance(using=alias)
            return result
