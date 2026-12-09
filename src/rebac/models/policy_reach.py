"""Restriction reach through the loader-built, composed policy at a write boundary."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from ..composition import compose, group_overrides, split_stale_overrides
from ..errors import SchemaError
from ..schema.ast import PermExpr
from ..schema.graph import Key, dependency_closures
from ..schema.parser import parse_permission_expression
from ..schema.stored import StoredSchema, load_stored_schema
from .overrides import SchemaOverride

RESTRICTIVE = frozenset(
    {SchemaOverride.KIND_TIGHTEN, SchemaOverride.KIND_DISABLE, SchemaOverride.KIND_RECAVEAT}
)
_ARM_FIELDS = ("kind", "target_ct_id", "target_pk", "expression")


def _same_arm(before: SchemaOverride, after: SchemaOverride) -> bool:
    return all(getattr(before, key) == getattr(after, key) for key in _ARM_FIELDS)


@dataclass
class PolicyWriteReport:
    before_stale: int | None = None
    newly_stale: list[SchemaOverride] = field(default_factory=list)
    lost: list[tuple[int, str, str]] = field(default_factory=list)
    uninspectable: list[str] = field(default_factory=list)


@dataclass
class PolicyState:
    stored: StoredSchema
    overrides: list[SchemaOverride]
    at: datetime
    stale: list[SchemaOverride] = field(default_factory=list)
    targets: dict[int, Key] = field(default_factory=dict)
    reached: set[tuple[int, str, str]] = field(default_factory=set)
    errors: dict[int, str] = field(default_factory=dict)

    @classmethod
    def read(cls, using: str, *, at: datetime) -> PolicyState:
        stored = load_stored_schema(using, for_policy_write=True)
        rows = list(SchemaOverride.objects.using(using).select_related("target_ct").order_by("pk"))
        state = cls(stored, rows, at)
        groups = group_overrides(
            rows, permission_targets=stored.permission_targets, caveat_targets=stored.caveat_targets
        )
        for (_, type_, name), grouped in groups[0].items():
            state.targets.update((row.pk, (type_, name)) for row in grouped)
        for name, grouped in groups[1].items():
            state.targets.update((row.pk, ("caveat", name)) for row in grouped)
        try:
            applicable, state.stale = split_stale_overrides(stored.schema, rows, groups=groups)
            selected = [row for row in applicable if row.kind in RESTRICTIVE or state.active(row)]
            selected_groups = group_overrides(
                selected,
                permission_targets=stored.permission_targets,
                caveat_targets=stored.caveat_targets,
            )
            effective = compose(stored.schema, selected, groups=selected_groups)
            roots: dict[Key, PermExpr] = {
                (state.targets[row.pk][0], f"override:{row.pk}"): parse_permission_expression(
                    row.expression
                )
                for row in applicable
                if row.kind in RESTRICTIVE and row.kind != SchemaOverride.KIND_RECAVEAT
            }
            closures = dependency_closures(effective, expressions=roots) if roots else {}
            for row in rows:
                target = state.targets.get(row.pk)
                if row.kind not in RESTRICTIVE or target is None:
                    continue
                root = (target[0], f"override:{row.pk}")
                reached = (closures.get(root, frozenset()) - {root}) | {target}
                state.reached.update((row.pk, *key) for key in sorted(reached))
                errors = [
                    f"{t}#{n}: {stored.errors[t, n]}"
                    for t, n in sorted(reached)
                    if (t, n) in stored.errors
                ]
                if errors:
                    state.errors[row.pk] = "; ".join(errors)
        except SchemaError as exc:
            # Keep an explicit unknown, never an empty-before authorization.
            state.errors = {row.pk: str(exc) for row in rows if row.kind in RESTRICTIVE}
        return state

    def active(self, row: SchemaOverride) -> bool:
        return row.expires_at is None or row.expires_at > self.at

    def reach(self) -> set[tuple[int, str, str]]:
        return self.reached

    def only_releases(self, after: PolicyState) -> bool:
        """Deleting/expiring overrides alone is an intentional policy edit."""
        if (
            self.stored.schema != after.stored.schema
            or self.stored.errors != after.stored.errors
            or self.stored.permission_targets != after.stored.permission_targets
            or self.stored.caveat_targets != after.stored.caveat_targets
        ):
            return False
        before = {row.pk: row for row in self.overrides}
        for row in after.overrides:
            old = before.get(row.pk)
            if old is None or not _same_arm(old, row):
                return False
            if old.expires_at != row.expires_at and after.active(row):
                return False
        return True

    def compare(self, after: PolicyState, report: PolicyWriteReport) -> None:
        if self.only_releases(after):
            return
        previous = {row.pk: row for row in self.overrides}
        # Editing an arm intentionally releases it, like delete plus create.
        # The write owner validates the new arm's applicability separately.
        retained = {
            row.pk
            for row in after.overrides
            if row.kind in RESTRICTIVE and row.pk in previous and _same_arm(previous[row.pk], row)
        }
        report.uninspectable = [
            f"Override {pk}: {error}" for pk, error in sorted(self.errors.items()) if pk in retained
        ]
        report.lost = sorted(loss for loss in self.reached - after.reached if loss[0] in retained)
        # A replacement row with the same name cannot rescue a dangling GFK.
        report.lost = sorted(
            set(report.lost)
            | {
                (pk, *key)
                for pk, key in self.targets.items()
                if pk in retained and pk not in after.targets
            }
        )
        stale_before = {row.pk for row in self.stale}
        newly_lost = {pk for pk, _, _ in report.lost}
        report.newly_stale = [
            row
            for row in after.stale
            if after.active(row) and (row.pk not in stale_before or row.pk in newly_lost)
        ]
