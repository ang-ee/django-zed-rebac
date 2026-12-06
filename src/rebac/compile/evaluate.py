"""Residual caveat and depth provenance for an uncertain point check.

This evaluator never authorizes.  The compiled SQL lower bound is the sole
allow authority.  Here we name the unresolved inputs only after SQL reported
``LOWER = false, UPPER = true``.  A reduced Boolean decision diagram keeps
formula instances distinct and removes atoms that cannot affect the answer,
regardless of the order in which schema arms or tuples were read.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from types import SimpleNamespace
from typing import Any, cast

from django.db.models import Q, Value
from django.utils import timezone

from rebac.actors import anonymous_actor, is_anonymous_actor
from rebac.caveats import evaluate as evaluate_caveat
from rebac.codec import identity_codec
from rebac.conf import app_settings
from rebac.errors import PermissionDepthExceeded
from rebac.field_backing import (
    resolve_attribute_backing,
    resolve_const_backing,
    resolve_field_backing,
    resolve_lineage_backing,
)
from rebac.models import active_relationship_model
from rebac.schema.ast import (
    AttributeBinding,
    ConstBinding,
    Definition,
    FieldBinding,
    LineageBinding,
    PermArrow,
    PermBinOp,
    PermExpr,
    PermNil,
    PermRef,
    Relation,
    Schema,
)
from rebac.schema.walker import (
    find_relation,
    relationship_row_allowed_by_relation,
    tri_and,
    tri_minus,
)
from rebac.types import ObjectRef, SubjectRef, WildcardSubject

from .conditions import possible_row
from .predicate import Compiler
from .program import CompileProgram, Key


class _BDD:
    """Canonical ordered Boolean DAG, with terminals 0 and 1."""

    def __init__(self) -> None:
        self.nodes: list[tuple[int, int, int]] = [(-1, 0, 0), (-1, 1, 1)]
        self.unique: dict[tuple[int, int, int], int] = {}
        self.apply_cache: dict[tuple[str, int, int], int] = {}

    def atom(self, variable: int) -> int:
        return self._node(variable, 0, 1)

    def _node(self, variable: int, low: int, high: int) -> int:
        if low == high:
            return low
        key = variable, low, high
        if key not in self.unique:
            if len(self.unique) >= 100_000:
                raise PermissionDepthExceeded("Permission residual node budget exceeded")
            self.unique[key] = len(self.nodes)
            self.nodes.append(key)
        return self.unique[key]

    def _known(self, operator: str, left: int, right: int) -> int | None:
        if operator == "and":
            if left == 0 or right == 0:
                return 0
            if left == 1:
                return right
            if right == 1:
                return left
        if operator == "or":
            if left == 1 or right == 1:
                return 1
            if left == 0:
                return right
            if right == 0:
                return left
        if left == right:
            return left
        return self.apply_cache.get((operator, min(left, right), max(left, right)))

    def apply(self, operator: str, left: int, right: int) -> int:
        # Iterative postorder: the budget, rather than Python's stack size,
        # bounds a diagram with many independent variables.
        pending = [(left, right)]
        while pending:
            a, b = pending[-1]
            known = self._known(operator, a, b)
            if known is not None:
                pending.pop()
                continue
            variable = min(self.nodes[a][0], self.nodes[b][0])

            def branch(node: int, high: bool, variable: int) -> int:
                if self.nodes[node][0] != variable:
                    return node
                return self.nodes[node][2 if high else 1]

            low_pair = branch(a, False, variable), branch(b, False, variable)
            high_pair = branch(a, True, variable), branch(b, True, variable)
            low = self._known(operator, *low_pair)
            high = self._known(operator, *high_pair)
            if low is None:
                pending.append(low_pair)
            elif high is None:
                pending.append(high_pair)
            else:
                if len(self.apply_cache) >= 200_000:
                    raise PermissionDepthExceeded("Permission residual reduction budget exceeded")
                self.apply_cache[operator, min(a, b), max(a, b)] = self._node(variable, low, high)
                pending.pop()
        result = self._known(operator, left, right)
        assert result is not None
        return result

    def relevant(self, root: int) -> frozenset[int]:
        found: set[int] = set()
        visited: set[int] = set()
        pending = [root]
        while pending:
            node = pending.pop()
            if node <= 1 or node in visited:
                continue
            visited.add(node)
            variable, low, high = self.nodes[node]
            found.add(variable)
            pending.extend((low, high))
        return frozenset(found)


@dataclass(frozen=True, slots=True)
class Residual:
    missing: frozenset[str]
    depth_relevant: bool


@dataclass(frozen=True, slots=True)
class _Edge:
    subject: SubjectRef
    caveat_name: str = ""
    caveat_context: Mapping[str, Any] | None = None
    caveat_key: str = ""


class _Evaluator:
    def __init__(
        self,
        schema: Schema,
        actor: SubjectRef,
        context: Mapping[str, Any] | None,
        using: str,
        now: datetime,
        program: CompileProgram | None = None,
    ) -> None:
        self.schema = schema
        self.actor = actor
        self.context = context
        self.using = using
        self.now = now
        self.diagram = _BDD()
        self.variables: dict[str, int] = {}
        self.missing: dict[int, frozenset[str]] = {}
        self.depth: set[int] = set()
        self.depth_limit = app_settings.REBAC_DEPTH_LIMIT
        # The caller's program of this schema, when it keeps one: building it walks the
        # whole schema.
        self.program = program if program is not None else CompileProgram.build(schema)
        self.rows_cache: dict[tuple[ObjectRef, str, bool, str, bool], tuple[_Edge, ...]] = {}
        self.candidates: dict[bool, Compiler] = {}
        self.loaded_components: set[tuple[frozenset[Key], bool]] = set()
        self.conditions: dict[str, int] = {}
        self.exact: dict[tuple[ObjectRef, str, bool], int] = {}

    def _variable(
        self, identity: str, *, missing: frozenset[str] = frozenset(), depth: bool = False
    ) -> int:
        variable = self.variables.setdefault(identity, len(self.variables))
        if missing:
            self.missing[variable] = missing
        if depth:
            self.depth.add(variable)
        return self.diagram.atom(variable)

    def _condition(self, edge: _Edge) -> int:
        if not edge.caveat_name:
            return 1
        if edge.caveat_key in self.conditions:
            return self.conditions[edge.caveat_key]
        caveat = self.schema.get_caveat(edge.caveat_name)
        if caveat is None:
            return 0
        verdict, names = evaluate_caveat(
            caveat, dict(edge.caveat_context or {}), dict(self.context or {})
        )
        # The key is an opaque write-owned identity.  Recomputing it from a
        # JSONB round trip can merge distinct original numeric payloads.
        value = (
            int(verdict)
            if verdict is not None
            else self._variable(f"caveat:{edge.caveat_key}", missing=frozenset(names))
        )
        self.conditions[edge.caveat_key] = value
        return value

    def _candidate_compiler(self, constraint: bool) -> Compiler:
        if constraint not in self.candidates:
            self.candidates[constraint] = Compiler(
                self.schema,
                self.actor,
                self.using,
                program=self.program,
                tagged=self.program.tagged,
                now=Value(self.now),
                constraint=constraint,
            )
        return self.candidates[constraint]

    def _stored_edge(self, relation: Relation, row: Mapping[str, Any]) -> _Edge | None:
        if row["expires_at"] is not None and row["expires_at"] <= self.now:
            return None
        source = _Edge(
            SubjectRef.of(row["subject_type"], row["subject_id"], row["subject_relation"]),
            row["caveat_name"],
            row["caveat_context"],
            row["caveat_key"],
        )
        candidate_row = SimpleNamespace(
            subject_type=source.subject.subject_type,
            subject_id=source.subject.subject_id,
            optional_subject_relation=source.subject.optional_relation,
            expires_at=row["expires_at"],
            caveat_name=source.caveat_name,
        )
        return source if relationship_row_allowed_by_relation(relation, candidate_row) else None

    @staticmethod
    def _ordered_rows(rows: list[_Edge]) -> tuple[_Edge, ...]:
        return tuple(
            sorted(
                rows,
                key=lambda edge: (str(edge.subject), edge.caveat_name, str(edge.caveat_context)),
            )
        )

    def _component_rows(self, component: frozenset[Key], constraint: bool) -> None:
        """Read possible edges once, without repeating the recursive SQL closure."""
        if (component, constraint) in self.loaded_components:
            return
        compiler = self._candidate_compiler(constraint)
        declarations: dict[Key, Relation] = {}
        selected = Q(pk__in=[])
        for type_, name in sorted(component):
            definition = self.schema.get_definition(type_)
            assert definition is not None
            relation = find_relation(definition, name)
            assert relation is not None
            declarations[type_, name] = relation
            selected |= Q(resource_type=type_, relation=name) & possible_row(
                compiler, relation, constraint=constraint
            )
        rows = compiler.statement(
            cast(Any, active_relationship_model().objects.using(self.using))
            .wire_projection(identity_probes=True)
            .filter(selected)
            .values(
                "resource_type",
                "resource_id",
                "relation",
                "subject_type",
                "subject_id",
                "subject_relation",
                "caveat_name",
                "caveat_context",
                "caveat_key",
                "expires_at",
            )
        )
        grouped: dict[tuple[ObjectRef, str, bool, str, bool], list[_Edge]] = {}
        for row in rows.iterator(chunk_size=1000):
            declaration = declarations[row["resource_type"], row["relation"]]
            if (source := self._stored_edge(declaration, row)) is not None:
                cache_key = (
                    ObjectRef(row["resource_type"], row["resource_id"]),
                    row["relation"],
                    True,
                    "",
                    constraint,
                )
                grouped.setdefault(cache_key, []).append(source)
        self.rows_cache.update({key: self._ordered_rows(value) for key, value in grouped.items()})
        self.loaded_components.add((component, constraint))

    def _rows(
        self,
        resource: ObjectRef,
        relation: Relation,
        definition: Definition,
        *,
        membership: bool = False,
        target: str = "",
        constraint: bool = False,
    ) -> tuple[_Edge, ...]:
        # Membership and arrows need only targets that may contain the actor;
        # enumeration retains all rows in its own cache.
        cache_key = resource, relation.name, membership, target, constraint
        if cache_key in self.rows_cache:
            return self.rows_cache[cache_key]
        dispatch = resource.resource_type, relation.name
        if membership and dispatch in self.program.stored_sets:
            self._component_rows(self.program.components[dispatch], constraint)
            return self.rows_cache.get(cache_key, ())
        result: list[_Edge] = []
        backing = relation.backing
        if isinstance(backing, FieldBinding):
            resolved = resolve_field_backing(definition, relation)
            if resolved is not None:
                codec = identity_codec(resolved.target_model, resolved.target_id_attr)
                target_ids = (
                    resolved.queryset(resource_id=resource.resource_id, using=self.using)
                    .order_by()
                    .values_list(resolved.target_values_path(), flat=True)
                    .distinct()
                )
                for value in target_ids.iterator(chunk_size=1000):
                    if value is not None:
                        allowed = relation.allowed_subjects[0]
                        result.append(
                            _Edge(
                                SubjectRef.of(
                                    resolved.target_resource_type,
                                    codec.wire(value, using=self.using),
                                    allowed.relation,
                                )
                            )
                        )
        elif isinstance(backing, AttributeBinding) and relation.has_backing(resource.resource_id):
            resolved_attribute = resolve_attribute_backing(definition, relation)
            if resolved_attribute is not None:
                for value in resolved_attribute.subject_ids(
                    resource.resource_id, using=self.using
                ).iterator(chunk_size=1000):
                    allowed = relation.allowed_subjects[0]
                    result.append(
                        _Edge(
                            SubjectRef.of(
                                resolved_attribute.target_resource_type,
                                str(value),
                                allowed.relation,
                            )
                        )
                    )
        elif isinstance(backing, LineageBinding):
            resolved_lineage = resolve_lineage_backing(definition, relation)
            if resolved_lineage is not None:
                codec = identity_codec(resolved_lineage.model, resolved_lineage.identity)
                lineage = (
                    resolved_lineage.lineage(resource.resource_id, using=self.using)
                    .order_by()
                    .values_list(resolved_lineage.identity, flat=True)
                )
                for value in lineage.iterator(chunk_size=1000):
                    if value is not None:
                        result.append(
                            _Edge(
                                SubjectRef.of(
                                    resolved_lineage.resource_type,
                                    codec.wire(value, using=self.using),
                                )
                            )
                        )
        elif isinstance(backing, ConstBinding):
            resolved_const = resolve_const_backing(definition, relation)
            if resolved_const is not None and resolved_const.matches(
                resource.resource_id, using=self.using
            ):
                allowed = relation.allowed_subjects[0]
                result.append(
                    _Edge(SubjectRef.of(allowed.type, backing.target_id, allowed.relation))
                )

        if not relation.has_backing(resource.resource_id):
            rows = (
                cast(Any, active_relationship_model().objects.using(self.using))
                .for_resource(resource.resource_type, resource.resource_id)
                .filter(relation=relation.name)
                .wire_projection(identity_probes=True)
                .values(
                    "subject_type",
                    "subject_id",
                    "subject_relation",
                    "caveat_name",
                    "caveat_context",
                    "caveat_key",
                    "expires_at",
                )
            )
            if membership or target:
                compiler = self._candidate_compiler(constraint)
                rows = compiler.statement(
                    rows.filter(possible_row(compiler, relation, target, constraint=constraint))
                )
            for row in rows.iterator(chunk_size=1000):
                if (source := self._stored_edge(relation, row)) is not None:
                    result.append(source)
        value = self._ordered_rows(result)
        self.rows_cache[cache_key] = value
        return value

    def node(
        self,
        resource: ObjectRef,
        name: str,
        seen: frozenset[tuple[ObjectRef, str]],
        visits: Mapping[Key, int],
        constraint: bool = False,
    ) -> int:
        dispatch = resource.resource_type, name
        definition = self.schema.get_definition(resource.resource_type)
        if definition is None:
            return 0
        relation = find_relation(definition, name)
        if (
            relation is not None or self.schema.get_permission(*dispatch) is not None
        ) and self.actor == SubjectRef(resource, name):
            return 1
        exact = dispatch in self.program.stored_sets
        if exact:
            return self._component(resource, name, seen, visits, constraint)
        count = visits.get(dispatch, 0)
        if not exact and dispatch in self.program.recursive and count > self.depth_limit:
            return self._variable(f"depth:{resource}#{name}", depth=True)
        key = resource, name
        if key in seen:
            if not exact and dispatch in self.program.recursive:
                # A data cycle can keep the bounded SQL upper branch open.
                # Preserve that uncertainty, including under subtraction.
                return self._variable(f"depth:{resource}#{name}", depth=True)
            return 0
        seen = seen | {key}
        visits = {**visits, dispatch: count + 1}
        permission = self.schema.get_permission(resource.resource_type, name)
        if permission is not None:
            return self.expression(
                permission.expression, definition, resource, seen, visits, constraint
            )
        if relation is None:
            return 0
        result = 0
        for row in self._rows(
            resource, relation, definition, membership=True, constraint=constraint
        ):
            direct = not row.subject.optional_relation and row.subject == self.actor
            wildcard = (
                (constraint or not self.actor.optional_relation)
                and row.subject.subject_type == self.actor.subject_type
                and row.subject.subject_id == "*"
                and not row.subject.optional_relation
            )
            member = (
                self.node(
                    row.subject.object, row.subject.optional_relation, seen, visits, constraint
                )
                if row.subject.optional_relation
                else 0
            )
            member = 1 if direct or wildcard else member
            if member:
                arm = self.diagram.apply("and", self._condition(row), member)
                result = self.diagram.apply("or", result, arm)
        return result

    def _component(
        self,
        resource: ObjectRef,
        name: str,
        seen: frozenset[tuple[ObjectRef, str]],
        visits: Mapping[Key, int],
        constraint: bool,
    ) -> int:
        """Reach nodes once, then propagate monotone BDD answers to a fixed point."""
        root = resource, name, constraint
        if root in self.exact:
            return self.exact[root]
        component = self.program.components[(resource.resource_type, name)]
        pending = [root]
        values: dict[tuple[ObjectRef, str, bool], int] = {}
        parents: dict[
            tuple[ObjectRef, str, bool], list[tuple[tuple[ObjectRef, str, bool], _Edge]]
        ] = {}
        while pending:
            key = pending.pop()
            if key in values:
                continue
            if key in self.exact:
                values[key] = self.exact[key]
                continue
            obj, relation_name, _ = key
            definition = self.schema.get_definition(obj.resource_type)
            assert definition is not None
            relation = find_relation(definition, relation_name)
            assert relation is not None
            value = int(self.actor == SubjectRef(obj, relation_name))
            for row in self._rows(
                obj, relation, definition, membership=True, constraint=constraint
            ):
                # Reserve the traversal's variable order without allocating a
                # diagram node. A dead child never materializes its condition.
                if row.caveat_name:
                    self.variables.setdefault(f"caveat:{row.caveat_key}", len(self.variables))
                subject = row.subject
                target = subject.subject_type, subject.optional_relation
                if subject.optional_relation and target in component:
                    child = subject.object, subject.optional_relation, constraint
                    parents.setdefault(child, []).append((key, row))
                    pending.append(child)
                    continue
                member = (
                    self.node(subject.object, subject.optional_relation, seen, visits, constraint)
                    if subject.optional_relation
                    else int(
                        subject == self.actor
                        or (
                            subject.subject_type == self.actor.subject_type
                            and subject.subject_id == "*"
                            and (constraint or not self.actor.optional_relation)
                        )
                    )
                )
                if member:
                    value = self.diagram.apply(
                        "or", value, self.diagram.apply("and", self._condition(row), member)
                    )
            values[key] = value
        changed = deque(key for key, value in values.items() if value)
        queued = set(changed)
        while changed:
            child = changed.popleft()
            queued.remove(child)
            for parent, row in parents.get(child, ()):
                value = self.diagram.apply(
                    "or",
                    values[parent],
                    self.diagram.apply("and", self._condition(row), values[child]),
                )
                if value != values[parent]:
                    values[parent] = value
                    if parent not in queued:
                        changed.append(parent)
                        queued.add(parent)
        self.exact.update(values)
        return values[root]

    def expression(
        self,
        expr: PermExpr,
        definition: Definition,
        resource: ObjectRef,
        seen: frozenset[tuple[ObjectRef, str]],
        visits: Mapping[Key, int],
        constraint: bool = False,
    ) -> int:
        if isinstance(expr, PermNil):
            return 0
        if isinstance(expr, PermRef):
            if expr.name == "anonymous":
                return int(is_anonymous_actor(self.actor))
            if expr.name == "authenticated":
                return int(not is_anonymous_actor(self.actor) and bool(self.actor.subject_id))
            return self.node(resource, expr.name, seen, visits, constraint)
        if isinstance(expr, PermArrow):
            relation = find_relation(definition, expr.via)
            if relation is None:
                return 0
            result = 0
            for row in self._rows(
                resource, relation, definition, target=expr.target, constraint=constraint
            ):
                target = self.node(row.subject.object, expr.target, seen, visits, constraint)
                if target:
                    arm = self.diagram.apply("and", self._condition(row), target)
                    result = self.diagram.apply("or", result, arm)
            return result
        if isinstance(expr, PermBinOp):
            left = self.expression(expr.left, definition, resource, seen, visits, constraint)
            right = self.expression(
                expr.right, definition, resource, seen, visits, constraint or expr.op in {"&", "-"}
            )
            if expr.op == "+":
                return self.diagram.apply("or", left, right)
            if expr.op == "&":
                return self._set_site(expr, resource, left, right, subtract=False)
            if expr.op == "-":
                return self._set_site(expr, resource, left, right, subtract=True)
        raise TypeError(f"Unsupported permission expression: {expr!r}")

    def _set_site(
        self,
        expr: PermBinOp,
        resource: ObjectRef,
        left: int,
        right: int,
        *,
        subtract: bool,
    ) -> int:
        """Preserve the reference's three-state set-operation boundary.

        Monotone path alternatives share caveat atoms.  A named intersection
        or subtraction first settles its operands as three-state values, then
        contributes one opaque site atom to surrounding alternatives.  Thus
        ``A - A`` with undecided A remains conditional, as the reference does.
        """

        left_value = bool(left) if left <= 1 else None
        right_value = bool(right) if right <= 1 else None
        value = tri_minus(left_value, right_value) if subtract else tri_and(left_value, right_value)
        if value is not None:
            return int(value)
        relevant = self.diagram.relevant(left) | self.diagram.relevant(right)
        missing = frozenset().union(
            *(self.missing.get(variable, frozenset()) for variable in relevant)
        )
        return self._variable(
            f"site:{resource}:{id(expr)}",
            missing=missing,
            depth=bool(relevant & self.depth),
        )

    def residual(self, resource: ObjectRef, action: str, constraint: bool = False) -> Residual:
        root = self.node(resource, action, frozenset(), {}, constraint)
        relevant = self.diagram.relevant(root)
        return Residual(
            missing=frozenset().union(
                *(self.missing.get(variable, frozenset()) for variable in relevant)
            ),
            depth_relevant=bool(relevant & self.depth),
        )

    def subjects(
        self,
        resource: ObjectRef,
        name: str,
        subject_type: str,
        seen: frozenset[tuple[ObjectRef, str]] = frozenset(),
    ) -> set[SubjectRef | WildcardSubject]:
        """Finite identity distinctions and wildcard classes on every source arm.

        This only gathers candidates; the compiled lower bound decides them.
        """

        key = resource, name
        if key in seen:
            return set()
        definition = self.schema.get_definition(resource.resource_type)
        if definition is None:
            return set()
        seen = seen | {key}
        permission = self.schema.get_permission(resource.resource_type, name)
        if permission is not None:
            permission_subjects = self._subjects_expr(
                permission.expression, definition, resource, subject_type, seen
            )
            if resource.resource_type == subject_type:
                permission_subjects.add(SubjectRef(resource, name))
            return permission_subjects
        relation = find_relation(definition, name)
        if relation is None:
            return set()
        found: set[SubjectRef | WildcardSubject] = set()
        if resource.resource_type == subject_type:
            found.add(SubjectRef(resource, name))
        for row in self._rows(resource, relation, definition):
            if row.subject.subject_type == subject_type and row.subject.subject_id:
                found.add(
                    WildcardSubject(row.subject.subject_type)
                    if row.subject.subject_id == "*" and not row.subject.optional_relation
                    else row.subject
                )
            if row.subject.optional_relation:
                found |= self.subjects(
                    row.subject.object, row.subject.optional_relation, subject_type, seen
                )
        return found

    def _subjects_expr(
        self,
        expr: PermExpr,
        definition: Definition,
        resource: ObjectRef,
        subject_type: str,
        seen: frozenset[tuple[ObjectRef, str]],
    ) -> set[SubjectRef | WildcardSubject]:
        if isinstance(expr, PermRef):
            anonymous = anonymous_actor()
            if expr.name == "anonymous":
                return {anonymous} if subject_type == anonymous.subject_type else set()
            if expr.name == "authenticated":
                return (
                    {WildcardSubject(subject_type)}
                    if subject_type != anonymous.subject_type
                    else set()
                )
            return self.subjects(resource, expr.name, subject_type, seen)
        if isinstance(expr, PermArrow):
            relation = find_relation(definition, expr.via)
            if relation is None:
                return set()
            found: set[SubjectRef | WildcardSubject] = set()
            for row in self._rows(resource, relation, definition):
                found |= self.subjects(row.subject.object, expr.target, subject_type, seen)
            return found
        if isinstance(expr, PermBinOp):
            left = self._subjects_expr(expr.left, definition, resource, subject_type, seen)
            return left | self._subjects_expr(expr.right, definition, resource, subject_type, seen)
        return set()


def residual(
    *,
    schema: Schema,
    resource: ObjectRef,
    action: str,
    actor: SubjectRef,
    context: Mapping[str, Any] | None,
    using: str,
    constraint: bool = False,
) -> Residual:
    """Report inputs that may change an uncertain SQL result; never allow."""

    return _Evaluator(schema, actor, context, using, timezone.now()).residual(
        resource, action, constraint
    )


def named_subjects(
    *,
    schema: Schema,
    resource: ObjectRef,
    action: str,
    subject_type: str,
    using: str,
    program: CompileProgram | None = None,
) -> list[SubjectRef | WildcardSubject]:
    """The subjects of a type that a source path from ``resource`` names.

    Only the tuples, backed columns and constants on paths above this one
    resource are read; no table is enumerated.
    """

    evaluator = _Evaluator(
        schema,
        SubjectRef.of("rebac/internal", ""),
        None,
        using,
        timezone.now(),
        program=program,
    )
    return sorted(evaluator.subjects(resource, action, subject_type), key=str)
