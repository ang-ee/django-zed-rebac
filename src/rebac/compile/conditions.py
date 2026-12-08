"""Caveat decisions for predicates over live relationship tuples.

The decision for a caveat instance depends on its name, pinned context, the
schema and request context, not on the tuple that contains it.  A tuple written
after preparation is therefore allowed by the lower bound only if its exact
instance was already decided true.  Unknown instances remain in the upper
bound, which is required for sound subtraction.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, cast

from django.db.models import F, Q, QuerySet, Value
from django.db.models.functions import Concat, StrIndex
from django.db.models.lookups import GreaterThan

from rebac.compile import formulas as conditions
from rebac.models import active_relationship_model
from rebac.schema.ast import (
    PermArrow,
    PermBinOp,
    PermExpr,
    PermRef,
    Relation,
    Schema,
    is_builtin_reference,
)
from rebac.types import SubjectRef

from .ctes import coalesce_recursion_hints, isolated, statement_now
from .predicate import At, Bound, Compiler
from .program import CompileProgram

type Key = tuple[str, str]


def possible_row(
    compiler: Compiler, relation: Relation, target: str = "", *, constraint: bool = False
) -> Q:
    """Rows whose target may contain the actor, with every caveat undecided.

    ``target`` names an arrow's destination. Otherwise the row is a membership
    edge. This is an upper bound only: it can discard a row, never grant one.
    """
    possible = Q(pk__in=[])
    for allowed in relation.allowed_subjects:
        shape = Q(subject_type=allowed.type, subject_relation=allowed.relation)
        destination = target or allowed.relation
        if destination:
            possible |= shape & compiler.holds(
                (allowed.type, destination),
                At(allowed.type, F("subject_id"), None, False),
                Bound.UPPER,
            )
        elif allowed.type == compiler.actor.subject_type:
            ids = [compiler.actor.subject_id] if not compiler.actor.optional_relation else []
            # Preparation uses constraint mode to cover exclusions too. The
            # final compiled predicate still applies the exact wildcard rule.
            if not compiler.actor.optional_relation or constraint:
                ids.append("*")
            possible |= shape & Q(subject_id__in=ids)
    return possible


def _relation_uses(schema: Schema, root: Key) -> dict[Key, set[str]]:
    """Membership and arrow destinations that consume each tuple relation."""
    uses: dict[Key, set[str]] = {}
    visited: set[Key] = set()

    def expression(type_: str, expr: PermExpr) -> None:
        if isinstance(expr, PermRef):
            node((type_, expr.name))
        elif isinstance(expr, PermBinOp):
            expression(type_, expr.left)
            expression(type_, expr.right)
        elif isinstance(expr, PermArrow):
            definition = schema.get_definition(type_)
            if definition is None:
                return
            relation = next((r for r in definition.relations if r.name == expr.via), None)
            if relation is not None:
                uses.setdefault((type_, expr.via), set()).add(expr.target)
                for allowed in relation.allowed_subjects:
                    node((allowed.type, expr.target))

    def node(key: Key) -> None:
        if key in visited:
            return
        visited.add(key)
        definition = schema.get_definition(key[0])
        if definition is None:
            return
        permission = schema.get_permission(*key)
        if permission is not None:
            expression(key[0], permission.expression)
            return
        relation = next((r for r in definition.relations if r.name == key[1]), None)
        if relation is not None:
            uses.setdefault(key, set()).add("")
            for allowed in relation.allowed_subjects:
                if allowed.relation:
                    node((allowed.type, allowed.relation))

    node(root)
    return uses


def _keys_q(field: str, keys: frozenset[str]) -> Q:
    """Keep the number of SQL parameters bounded even for large decided sets."""
    if len(keys) <= 128:
        return Q(**{f"{field}__in": tuple(sorted(keys))})
    # Delimit both sides so an absent key, a prefix or the empty key cannot
    # match. These are opaque write-owned hex digests, not SQL fragments.
    return Q(
        GreaterThan(
            StrIndex(
                Value("," + ",".join(sorted(keys)) + ","), Concat(Value(","), F(field), Value(","))
            ),
            Value(0),
        )
    )


def reachable_relations(schema: Schema, key: Key) -> frozenset[Key]:
    """Find tuple relations whose caveats can affect ``key``.

    Visit arrows and subject-set memberships as well as permission refs.  The
    visited-node set bounds this metadata walk even when the policy is
    recursive; SQL evaluation handles that recursion separately.
    """

    visited: set[Key] = set()
    relations: set[Key] = set()

    def expression(type_: str, expr: PermExpr) -> None:
        if isinstance(expr, PermRef):
            if not is_builtin_reference(expr.name):
                node((type_, expr.name))
        elif isinstance(expr, PermArrow):
            node((type_, expr.via))
            definition = schema.get_definition(type_)
            if definition is None:
                return
            relation = next((r for r in definition.relations if r.name == expr.via), None)
            if relation is not None:
                for allowed in relation.allowed_subjects:
                    node((allowed.type, expr.target))
        elif isinstance(expr, PermBinOp):
            expression(type_, expr.left)
            expression(type_, expr.right)

    def node(current: Key) -> None:
        if current in visited:
            return
        visited.add(current)
        definition = schema.get_definition(current[0])
        if definition is None:
            return
        permission = next((p for p in definition.permissions if p.name == current[1]), None)
        if permission is not None:
            expression(current[0], permission.expression)
            return
        relation: Relation | None = next(
            (r for r in definition.relations if r.name == current[1]), None
        )
        if relation is None:
            return
        relations.add(current)
        for allowed in relation.allowed_subjects:
            if allowed.relation:
                node((allowed.type, allowed.relation))

    node(key)
    return frozenset(relations)


def caveated_relations(schema: Schema, key: Key) -> frozenset[Key]:
    """The tuple relations ``key`` reaches that allow a caveated subject."""
    return frozenset(
        (type_, relation)
        for type_, relation in reachable_relations(schema, key)
        if (
            (definition := schema.get_definition(type_)) is not None
            and any(
                r.name == relation and any(allowed.with_caveat for allowed in r.allowed_subjects)
                for r in definition.relations
            )
        )
    )


@dataclass(frozen=True, slots=True)
class CaveatVerdicts:
    """Decided condition keys and the missing inputs of undecided instances."""

    true_keys: frozenset[str]
    false_keys: frozenset[str]
    unknown: Mapping[str, frozenset[str]]

    @classmethod
    def prepare(
        cls,
        schema: Schema,
        key: Key,
        *,
        context: Mapping[str, Any] | None,
        using: str,
        caveated: frozenset[Key] | None = None,
        actors: Iterable[SubjectRef] | None = None,
        program: CompileProgram | None = None,
    ) -> CaveatVerdicts:
        """Decide the caveat instances ``key`` reaches.

        ``caveated`` is ``caveated_relations(schema, key)`` when the caller
        keeps it for the policy. ``actors`` scopes preparation to their union;
        ``None`` is the correlated-actor case, which needs every candidate.
        """
        if caveated is None:
            caveated = caveated_relations(schema, key)
        if not caveated:
            return cls(frozenset(), frozenset(), {})

        base = (
            cast(Any, active_relationship_model().objects.using(using))
            .wire_projection(identity_probes=True)
            .order_by()
        )
        uses = _relation_uses(schema, key) if actors is not None else {}
        subjects = tuple(sorted(set(actors), key=str)) if actors is not None else (None,)
        now = Value(statement_now())
        scoped: list[QuerySet[Any]] = []
        for actor in subjects:
            compiler = (
                Compiler(
                    schema,
                    actor,
                    using,
                    program=program,
                    constraint=True,
                    now=now,
                    tagged=program.tagged if program is not None else None,
                )
                if actor is not None
                else None
            )
            selected = Q(pk__in=[])
            for type_, relation in sorted(caveated):
                rows_for_relation = Q(resource_type=type_, relation=relation)
                if compiler is not None:
                    definition = schema.get_definition(type_)
                    assert definition is not None
                    declaration = next(r for r in definition.relations if r.name == relation)
                    possible = Q(pk__in=[])
                    for target in sorted(uses.get((type_, relation), ())):
                        possible |= possible_row(compiler, declaration, target, constraint=True)
                    rows_for_relation &= possible
                selected |= rows_for_relation
            candidates = base.filter(selected)
            scoped.append(compiler.statement(candidates) if compiler is not None else candidates)
        if not scoped:
            return cls(frozenset(), frozenset(), {})
        if len(scoped) == 1:
            rows = scoped[0]
        else:
            # Each actor owns its subquery's CTE bindings. Combining their
            # predicates under one compiler would mix distinct actor bindings.
            selected = Q(pk__in=[])
            for candidates in scoped:
                selected |= Q(pk__in=candidates.values("pk"))
            rows = base.filter(selected)
        rows = (
            rows.exclude(caveat_name="")
            .values_list("caveat_name", "caveat_context", "caveat_key")
            .distinct()
        )
        seen: set[str] = set()
        true_keys: set[str] = set()
        false_keys: set[str] = set()
        unknown: dict[str, frozenset[str]] = {}
        # This read can run during another statement's compilation. The plain
        # outer SELECT leaves each actor's nested WITH independent of the others.
        with isolated():
            for name, pinned, stored_key in coalesce_recursion_hints(rows).iterator(
                chunk_size=1000
            ):
                formula = conditions.leaf(name, pinned)
                # PostgreSQL JSONB may render a stored JSON number differently
                # from the caller's original serialization. The write owner
                # keeps the opaque key paired with its context atomically.
                if not stored_key or stored_key in seen:
                    continue
                seen.add(stored_key)
                verdict, missing = conditions.evaluate(formula, schema, context)
                if verdict is True:
                    true_keys.add(stored_key)
                elif verdict is False:
                    false_keys.add(stored_key)
                else:
                    unknown[stored_key] = missing
        return cls(frozenset(true_keys), frozenset(false_keys), unknown)

    @property
    def empty(self) -> bool:
        """No caveated tuple is in reach: both bounds read the same rows."""
        return not (self.true_keys or self.false_keys or self.unknown)

    def condition_q(self, prefix: str, bound: Any) -> Q:
        """The two-valued condition on a tuple row for one bound."""

        name = f"{prefix}caveat_name"
        digest = f"{prefix}caveat_key"
        lower = str(getattr(bound, "value", bound)).lower() == "lower"
        if lower:
            unconditional = Q(**{name: ""})
            if not self.true_keys:
                return unconditional
            return unconditional | _keys_q(digest, self.true_keys)
        if not self.false_keys:
            return Q()
        return ~_keys_q(digest, self.false_keys)
