"""Stored names needed by the policy owner's restriction guard, without backings."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from django.db.models import Q

from ..composition import _group_overrides, split_stale_overrides
from ..errors import SchemaError
from ..schema.ast import (
    BUILTIN_ACTOR_TYPES,
    Caveat,
    Definition,
    PermArrow,
    PermBinOp,
    PermExpr,
    Permission,
    PermNil,
    PermRef,
    Relation,
    Schema,
)
from ..schema.parser import parse_permission_expression
from .overrides import SchemaOverride
from .schema import SchemaCaveat, SchemaDefinition, SchemaPermission, SchemaRelation

type Name = tuple[str, str]
RESTRICTIVE = frozenset({"tighten", "disable", "recaveat"})


@dataclass
class PolicyWriteReport:
    before_stale: int | None = None
    newly_stale: list[SchemaOverride] = field(default_factory=list)
    lost: list[tuple[int, str, str]] = field(default_factory=list)


@dataclass
class PolicyState:
    overrides: list[SchemaOverride] = field(default_factory=list)
    stale: list[SchemaOverride] = field(default_factory=list)
    names: set[Name] = field(default_factory=set)
    targets: dict[int, Name] = field(default_factory=dict)
    expressions: dict[Name, list[str]] = field(default_factory=dict)
    subjects: dict[Name, Any] = field(default_factory=dict)

    @classmethod
    def read(cls, using: str, *, at: datetime) -> PolicyState:
        state = cls(
            overrides=list(
                SchemaOverride.objects.using(using)
                .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=at))
                .select_related("target_ct")
                .order_by("pk")
            )
        )
        if not state.overrides:
            return state
        relations: dict[int, list[Relation]] = {}
        permissions: dict[int, list[Permission]] = {}
        for relation in (
            SchemaRelation.objects.using(using).select_related("definition").order_by("pk")
        ):
            key = (relation.definition.resource_type, relation.name)
            state.names.add(key)
            state.subjects[key] = relation.allowed_subjects
            relations.setdefault(relation.definition.pk, []).append(Relation(relation.name, ()))
        for permission in (
            SchemaPermission.objects.using(using).select_related("definition").order_by("pk")
        ):
            key = (permission.definition.resource_type, permission.name)
            state.names.add(key)
            state.expressions[key] = [permission.expression]
            permissions.setdefault(permission.definition.pk, []).append(
                Permission(permission.name, PermNil())
            )
        caveats = list(SchemaCaveat.objects.using(using).order_by("pk"))
        state.names.update(("caveat", row.name) for row in caveats)
        # Applicability needs names only. Parse expressions lazily along actual
        # reach, so corrupt unrelated expressions/backings cannot erase "before".
        baseline = Schema(
            definitions=[
                Definition(
                    row.resource_type,
                    tuple(relations.get(row.pk, ())),
                    tuple(permissions.get(row.pk, ())),
                )
                for row in SchemaDefinition.objects.using(using).order_by("pk")
            ],
            caveats=[Caveat(row.name, (), "") for row in caveats],
        )
        applicable, state.stale = split_stale_overrides(baseline, state.overrides)
        valid_ids = {row.pk for row in applicable}
        groups, caveat_groups = _group_overrides(state.overrides)
        for (_, type_, name), rows in groups.items():
            for override in rows:
                state.targets[override.pk] = (type_, name)
                if override.pk in valid_ids:
                    state.expressions[type_, name].append(override.expression)
        for name, rows in caveat_groups.items():
            for override in rows:
                state.targets[override.pk] = ("caveat", name)
        return state

    def reach(self) -> set[tuple[int, str, str]]:
        """Present names reached by each restriction, including its target row.

        Traverse even unapplicable arms: an already missing local name must not
        hide a later loss of another, previously present name in that same arm.
        """
        result: set[tuple[int, str, str]] = set()
        for row in self.overrides:
            target = self.targets.get(row.pk)
            if row.kind not in RESTRICTIVE or target is None:
                continue
            result.update((row.pk, type_, name) for type_, name in sorted(self._reach(row, target)))
        return result

    def _reach(self, row: SchemaOverride, target: Name) -> set[Name]:
        found = {target}
        pending: list[tuple[str, PermExpr]] = []
        if row.kind != "recaveat":
            pending.append((target[0], parse_permission_expression(row.expression)))
        visited: set[Name] = set()

        def visit(key: Name) -> None:
            if key in visited or key not in self.names:
                return
            visited.add(key)
            found.add(key)
            for expression in self.expressions.get(key, ()):
                pending.append((key[0], parse_permission_expression(expression)))
            for subject in self._subjects(key):
                if suffix := subject.get("relation"):
                    pending.append((subject["type"], PermRef(suffix)))

        while pending:
            type_, expr = pending.pop()
            match expr:
                case PermRef(name) if name not in BUILTIN_ACTOR_TYPES:
                    visit((type_, name))
                case PermArrow(via, name):
                    key = (type_, via)
                    if key in self.subjects:
                        found.add(key)
                        # Arrows ignore the subject-set suffix.
                        for subject in self._subjects(key):
                            visit((subject["type"], name))
                case PermBinOp(_, left, right):
                    pending.extend(((type_, left), (type_, right)))
        return found

    def _subjects(self, key: Name) -> list[dict[str, Any]]:
        values = self.subjects.get(key, [])
        if not isinstance(values, list) or any(
            not isinstance(value, dict)
            or not isinstance(value.get("type"), str)
            or not isinstance(value.get("relation", ""), str)
            for value in values
        ):
            raise SchemaError(f"Cannot inspect restriction reach through {key[0]}#{key[1]}.")
        return values

    def compare(
        self, after: PolicyState, before_reach: set[tuple[int, str, str]], report: PolicyWriteReport
    ) -> None:
        active = {row.pk for row in after.overrides if row.kind in RESTRICTIVE}
        report.lost = sorted(
            (pk, type_, name)
            for pk, type_, name in before_reach
            if pk in active
            and (
                (type_, name) not in after.names
                or (self.targets.get(pk) == (type_, name) and pk not in after.targets)
            )
        )
        stale_before = {row.pk for row in self.stale}
        newly_lost = {pk for pk, _, _ in report.lost}
        report.newly_stale = [
            row for row in after.stale if row.pk not in stale_before or row.pk in newly_lost
        ]
