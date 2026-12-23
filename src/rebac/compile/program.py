"""The recursive components of a policy, validated for the permission compiler.

The dependency graph is ``rebac.schema.graph.dispatch_graph``: authorization
dispatch, not model rows, including subject-set membership and arrow targets.
A recursive component is the set of nodes one statement may have to unroll
together.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field

from django.core import checks

from ..composition import TaggedComposition
from ..errors import SchemaError
from ..field_backing import (
    ResolvedFieldBacking,
    ResolvedLineageBacking,
    resolve_const_backing,
    resolve_field_backing,
)
from ..schema.ast import (
    ConstBinding,
    PermArrow,
    PermBinOp,
    PermExpr,
    PermRef,
    Relation,
    Schema,
    is_builtin_reference,
    member,
)
from ..schema.graph import Dependency, Key, dispatch_graph, strongly_connected_components
from ..schema.walker import find_relation

__all__ = ["CompileProgram", "Key", "program_errors"]


def _single_union_uses(schema: Schema) -> frozenset[Key]:
    """Relations named by one union arm, without another arrow target use.

    This is policy metadata, independent of the actor or a compiled statement.
    Different unions must retain a shared relation's own id set rather than
    each hiding another read inside a differently grouped operand.
    """
    uses: Counter[Key] = Counter()

    def visit(type_: str, expr: PermExpr, union: bool = False) -> None:
        if isinstance(expr, PermBinOp):
            visit(type_, expr.left, expr.op == "+")
            visit(type_, expr.right, expr.op == "+")
        elif isinstance(expr, PermRef) and union and not is_builtin_reference(expr.name):
            uses[(type_, expr.name)] += 1
        elif isinstance(expr, PermArrow):
            definition = schema.get_definition(type_)
            assert definition is not None
            relation = find_relation(definition, expr.via)
            if relation is not None:
                # A generic field arrow reaches every declared type, just like
                # its per-type spelling. Counting only its first backing would
                # hide a shared target relation inside a grouped union.
                for target in sorted({allowed.type for allowed in relation.allowed_subjects}):
                    uses[(target, expr.target)] += 1

    for definition in schema.definitions:
        for permission in definition.permissions:
            visit(definition.resource_type, permission.expression)
    return frozenset(key for key, count in uses.items() if count == 1)


# A field arm: its backing path, target type and target identity attribute.
type Arm = tuple[str, str, str]


@dataclass(frozen=True, slots=True)
class CompileProgram:
    """Validated, schema-sized dependencies and recursive components."""

    schema: Schema
    dependencies: dict[Key, tuple[Dependency, ...]]
    via_dependencies: dict[Key, tuple[Key, ...]]
    components: dict[Key, frozenset[Key]]
    recursive: frozenset[Key]
    alias_cycles: frozenset[Key]
    tagged: TaggedComposition | None = None
    stored_sets: frozenset[Key] = frozenset()
    single_union_uses: frozenset[Key] = frozenset()
    _lineages: dict[Key, ResolvedLineageBacking | None] = field(default_factory=dict, compare=False)
    _inherited: dict[tuple[Key, bool], tuple[Key, ...]] = field(default_factory=dict, compare=False)
    _covered: dict[tuple[Key, frozenset[Key]], bool] = field(default_factory=dict, compare=False)
    _named_ids: dict[str, frozenset[str]] = field(default_factory=dict, compare=False)
    _questions: dict[
        tuple[Key, tuple[tuple[Key, tuple[PermExpr, ...]], ...], bool],
        tuple[tuple[str, str, str], ...],
    ] = field(default_factory=dict, compare=False)

    @classmethod
    def build(cls, schema: Schema, *, tagged: TaggedComposition | None = None) -> CompileProgram:
        dependencies, via_dependencies = dispatch_graph(schema)
        graph = {
            key: {dep.target for dep in deps if dep.target in dependencies}
            for key, deps in dependencies.items()
        }
        components: dict[Key, frozenset[Key]] = {}
        recursive: set[Key] = set()
        alias_cycles: set[Key] = set()
        stored_sets: set[Key] = set()
        for members in strongly_connected_components(graph):
            component = frozenset(members)
            stored = all(
                (definition := schema.get_definition(key[0])) is not None
                and isinstance(relation := member(definition, key[1]), Relation)
                and relation.backing is None
                for key in members
            )
            for key in members:
                components[key] = component
            if len(members) > 1 or any(key in graph[key] for key in members):
                if stored:
                    stored_sets.update(component)
                traverses = False
                for key in members:
                    internal = [dep for dep in dependencies[key] if dep.target in component]
                    traverses |= any(dep.traverses for dep in internal)
                    if any(dep.negative for dep in internal):
                        raise SchemaError(
                            f"Recursive permission component {sorted(component)!r} "
                            "contains an exclusion dependency (rebac.E016)."
                        )
                    if len(internal) > 1 and not stored:
                        raise SchemaError(
                            f"Recursive permission component {sorted(component)!r} is nonlinear (rebac.E016)."
                        )
                (recursive if traverses else alias_cycles).update(members)
        return cls(
            schema,
            dependencies,
            via_dependencies,
            components,
            frozenset(recursive),
            frozenset(alias_cycles),
            tagged,
            stored_sets=frozenset(stored_sets),
            single_union_uses=_single_union_uses(schema),
        )

    def inherited_targets(self, root: Key, *, positive: bool = False) -> tuple[Key, ...]:
        """Positive single-valued field-arrow reach, derived once per program/root.

        Discovery is metadata only. An invalid backing is left for the actual
        compiler traversal, whose relation owner raises the contracted E009.
        Intersections, exclusions, tagged subtrees and recursion are boundaries.
        ``positive`` also follows intersections and the kept side of
        exclusions: every target in positive position, for a covered arm
        (``CONS.covered-read-scope``).
        """
        memo = root, positive
        if memo in self._inherited:
            return self._inherited[memo]
        found: set[Key] = set()
        seen: set[Key] = set()

        def expression(key: Key, expr: PermExpr) -> None:
            if self.tagged is not None and (
                id(expr) in self.tagged.arms or id(expr) in self.tagged.sites
            ):
                return
            if isinstance(expr, PermBinOp) and (expr.op == "+" or (positive and expr.op == "&")):
                expression(key, expr.left)
                expression(key, expr.right)
            elif isinstance(expr, PermBinOp) and positive and expr.op == "-":
                expression(key, expr.left)
            elif isinstance(expr, PermRef) and not is_builtin_reference(expr.name):
                visit((key[0], expr.name))
            elif isinstance(expr, PermArrow):
                definition = self.schema.get_definition(key[0])
                assert definition is not None
                relation = find_relation(definition, expr.via)
                arms = resolve_field_backing(definition, relation) if relation else ()
                for resolved in arms:
                    if resolved.single_valued:
                        target = (resolved.target_resource_type, expr.target)
                        if target not in self.recursive:
                            found.add(target)
                            visit(target)

        def visit(key: Key) -> None:
            if key in seen or key in self.recursive:
                return
            seen.add(key)
            permission = self.schema.get_permission(*key)
            if permission is not None:
                expression(key, permission.expression)

        visit(root)
        result = self._inherited[memo] = tuple(sorted(found))
        return result

    def covered(self, root: Key, witnessed: frozenset[Key]) -> bool:
        """Whether ``witnessed`` grants admit every row ``root`` can reach.

        ``witnessed`` are the ``inherited_targets`` the actor holds through a
        constant arm. A union covers a row when either side does, an
        intersection when both sides do; an exclusion, a
        stored relation, a tagged subtree or recursion covers nothing. A
        single-valued, unfiltered field arrow covers the rows its field
        resolves to the target type when that target is witnessed or itself
        covered. ``root`` is covered when it covers every row, or when its
        covered arms include every field arm the expression names, tagged
        subtrees included: only rows whose fields resolve to none of those
        targets are then left, which the covered read admits
        (``CONS.covered-read-scope``).
        """
        memo = root, witnessed
        if memo in self._covered:
            return self._covered[memo]
        visiting: set[Key] = set()

        def arms(key: Key, expr: PermArrow) -> tuple[ResolvedFieldBacking, ...]:
            definition = self.schema.get_definition(key[0])
            assert definition is not None
            relation = find_relation(definition, expr.via)
            return resolve_field_backing(definition, relation) if relation else ()

        def expression(
            key: Key, expr: PermExpr, named: set[Arm], live: bool = True
        ) -> frozenset[Arm] | None:
            """``None`` covers every row; a set, the rows its field arms resolve.

            A tagged subtree covers nothing, but still names its arms.
            """
            if live and (
                self.tagged is not None
                and (id(expr) in self.tagged.arms or id(expr) in self.tagged.sites)
            ):
                expression(key, expr, named, live=False)
                return frozenset()
            if isinstance(expr, PermBinOp):
                left = expression(key, expr.left, named, live)
                right = expression(key, expr.right, named, live)
                if not live:
                    return frozenset()
                if expr.op == "+":
                    return None if left is None or right is None else left | right
                if expr.op == "&":
                    return right if left is None else left if right is None else left & right
                return frozenset()
            if isinstance(expr, PermRef):
                if is_builtin_reference(expr.name):
                    return frozenset()
                found_ref = visit((key[0], expr.name), named)
                return found_ref if live else frozenset()
            if isinstance(expr, PermArrow):
                found = set()
                for resolved in arms(key, expr):
                    arm = resolved.path, resolved.target_resource_type, resolved.target_id_attr
                    named.add(arm)
                    target = resolved.target_resource_type, expr.target
                    if (
                        live
                        and resolved.single_valued
                        and not resolved.filters
                        and (target in witnessed or complete(target))
                    ):
                        found.add(arm)
                return frozenset(found)
            return frozenset()

        def visit(key: Key, named: set[Arm]) -> frozenset[Arm] | None:
            if key in witnessed:
                return None
            if key in visiting or key in self.recursive:
                return frozenset()
            permission = self.schema.get_permission(*key)
            if permission is None:
                return frozenset()
            visiting.add(key)
            try:
                return expression(key, permission.expression, named)
            finally:
                visiting.discard(key)

        def complete(key: Key) -> bool:
            named: set[Arm] = set()
            found = visit(key, named)
            if found is None:
                return True
            return bool(found) and named <= found

        result = self._covered[memo] = complete(root)
        return result

    def constant_questions(
        self,
        root: Key,
        *,
        decided: Mapping[Key, tuple[PermExpr, ...]] | None = None,
        even_exclusion_facts: bool = False,
    ) -> tuple[tuple[str, str, str], ...]:
        """Fixed-target arrow questions in granting reach, per root and choices.

        Follow aliases, arrows and subject sets, including tags and recursion,
        normally stopping at every exclusion's right operand. In the even mode,
        follow both polarities but collect questions only at positive occurrences.
        ``decided`` supplies the actual constant arms of keys this scope will
        dispatch to ``Compiler.constant`` at lower bounds outside convergence. Walk those arms,
        including their targets, without visiting their omitted siblings. A
        sibling reached by another path still receives its ordinary walk.
        Filters belong to each occurrence, not the question. Bare constant
        references are deferred. Invalid backings remain the compiler's to report.
        """
        decided = decided if decided is not None else {}
        memo = (root, tuple(sorted(decided.items())), even_exclusion_facts)
        if memo in self._questions:
            return self._questions[memo]
        found: set[tuple[str, str, str]] = set()
        seen: set[tuple[Key, bool]] = set()
        pending = [(root, True)]
        while pending:
            key, positive = pending.pop()
            if (key, positive) in seen:
                continue
            seen.add((key, positive))
            definition = self.schema.get_definition(key[0])
            if definition is None:
                continue
            permission = self.schema.get_permission(*key)
            if permission is None:
                # A relation dispatches to its allowed subject sets.
                pending.extend((dep.target, positive) for dep in self.dependencies.get(key, ()))
                continue
            # Missing arms are not proof that this key's ordinary expression
            # can be omitted. Only the caller's actual positive choice prunes.
            arms = decided.get(key) if positive else None
            expressions = [(expr, positive) for expr in arms or (permission.expression,)]
            while expressions:
                expr, polarity = expressions.pop()
                if isinstance(expr, PermBinOp):
                    expressions.append((expr.left, polarity))
                    if expr.op != "-" or even_exclusion_facts:
                        expressions.append(
                            (expr.right, not polarity if expr.op == "-" else polarity)
                        )
                elif isinstance(expr, PermRef) and not is_builtin_reference(expr.name):
                    pending.append(((key[0], expr.name), polarity))
                elif isinstance(expr, PermArrow):
                    relation = find_relation(definition, expr.via)
                    if relation is None:
                        continue
                    if isinstance(relation.backing, ConstBinding):
                        resolved = resolve_const_backing(definition, relation)
                        if resolved is None:
                            continue
                        allowed = relation.allowed_subjects[0]
                        target = self.schema.get_definition(allowed.type)
                        if target is None or (
                            allowed.relation
                            and not any(r.name == allowed.relation for r in target.relations)
                        ):
                            continue
                        if polarity and (allowed.type, expr.target) in self.dependencies:
                            found.add((allowed.type, expr.target, resolved.target_id))
                    pending.append(((key[0], expr.via), polarity))
                    pending.extend(
                        ((allowed.type, expr.target), polarity)
                        for allowed in relation.allowed_subjects
                    )
        result = self._questions[memo] = tuple(sorted(found))
        return result

    def named_ids(self, type_: str, *, root: Key | None = None) -> frozenset[str]:
        """The ids of ``type_`` the policy names, derived once per program/type.

        An allowed subject with an id, or a constant binding's target.
        """
        reachable = None if root is None else self.reachable(root)
        found = self._named_ids.get(type_) if reachable is None else None
        if found is not None:
            return found
        names: set[str] = set()
        for definition in self.schema.definitions:
            for relation in definition.relations:
                if (
                    reachable is not None
                    and (definition.resource_type, relation.name) not in reachable
                ):
                    continue
                for allowed in relation.allowed_subjects:
                    if allowed.type != type_:
                        continue
                    if allowed.id:
                        names.add(allowed.id)
                    if isinstance(relation.backing, ConstBinding):
                        names.add(relation.backing.target_id)
        found = frozenset(names)
        if reachable is None:
            self._named_ids[type_] = found
        return found

    def reachable(self, root: Key, *, stop: frozenset[Key] = frozenset()) -> frozenset[Key]:
        result: set[Key] = set()
        pending = [root]
        while pending:
            key = pending.pop()
            if key in result or key in stop:
                continue
            result.add(key)
            pending.extend(dep.target for dep in self.dependencies.get(key, ()))
            pending.extend(self.via_dependencies.get(key, ()))
        return frozenset(result)


def program_errors(schema: Schema) -> list[checks.CheckMessage]:
    """What makes the compiler refuse ``schema``, as system-check messages."""
    try:
        CompileProgram.build(schema)
    except SchemaError as exc:
        return [
            checks.Error(
                str(exc),
                hint="Keep exclusions outside a recursive component, and use the "
                "recursive permission once in each expression of the component.",
                id="rebac.E016",
            )
        ]
    return []
