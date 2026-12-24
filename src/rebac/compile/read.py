"""Execute compiled LocalBackend predicates.

A statement is compiled once per policy, permission and actor shape, and kept
as Django's own SQL with placeholders for the actor's id. Permission facts
remain predicates in the statement and are read when it executes.
"""

from __future__ import annotations

import sys
import weakref
from collections import OrderedDict
from collections.abc import Callable, Hashable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, fields, replace
from datetime import datetime
from itertools import batched
from sys import getsizeof
from threading import RLock
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, cast

from django.core.exceptions import EmptyResultSet
from django.db import connections, models
from django.db.models import Case, Count, Exists, Expression, F, Q, Subquery, Value, When
from django.db.models.expressions import Col, ColPairs
from django.db.models.fields.related_lookups import RelatedExact, RelatedIn, RelatedIsNull
from django.db.models.fields.tuple_lookups import TupleIn
from django.db.models.functions import Coalesce
from django.db.models.lookups import (
    Exact,
    GreaterThanOrEqual,
    In,
    IntegerFieldExact,
    IsNull,
    LessThan,
    Lookup,
)
from django.db.models.sql.compiler import SQLDeleteCompiler, SQLUpdateCompiler
from django.db.models.sql.constants import LOUTER
from django.db.models.sql.where import WhereNode
from django.utils import timezone
from django.utils.functional import cached_property
from django_cte import CTE, with_cte

from rebac import rowscope
from rebac._id import (
    _NATIVE_INTEGER_FIELDS,
    integer_primary_key,
    model_identity_fields,
    resource_id_attr,
)
from rebac.actors import is_anonymous_actor
from rebac.codec import identity_codec
from rebac.composition import TaggedComposition, compose_tagged, split_stale_overrides
from rebac.conf import app_settings
from rebac.errors import PermissionDepthExceeded, SchemaError
from rebac.evaluator import _backend_cache_key, _counting, _ctx_key, current_evaluator
from rebac.field_backing import (
    ResolvedAttributeBacking,
    ResolvedConstBacking,
    ResolvedFieldBacking,
    resolve_attribute_backing,
    resolve_field_backing,
)
from rebac.models import SchemaDefinition, active_relationship_model
from rebac.models.generation import SchemaGeneration
from rebac.resources import (
    model_for_resource_type,
    model_for_subject_type,
    model_read_action,
    model_resource_type,
    stores_rows,
)
from rebac.schema.ast import (
    AttributeBinding,
    ConstBinding,
    FieldBinding,
    LineageBinding,
    PermArrow,
    PermBinOp,
    PermExpr,
    PermRef,
    Schema,
)
from rebac.schema.cache import SchemaSnapshot, schema_operation
from rebac.schema.walker import find_permission, find_relation
from rebac.types import CheckItem, CheckResult, ObjectRef, SubjectRef, WildcardSubject
from rebac.watch import in_model_write

from . import At, Bound, Compiler, ctes
from .conditions import CaveatVerdicts, caveated_relations
from .ctes import Marker, safe_name, table_names
from .evaluate import named_subjects, residual
from .predicate import (
    _BOUND,
    PROFILE_ANY,
    ActorOperands,
    ActorShape,
    PointRow,
    TypeChoices,
    _and,
    _Param,
    actor_shape,
    bind,
    clock,
    is_false,
    is_true,
)
from .program import CompileProgram, Key

if TYPE_CHECKING:
    from rebac.backends.local import LocalBackend

_MANUAL_REVISION = Marker("manual schema revision")
# The most relationship rows an actor's grant profile reads to learn exact
# keys, for the rows that name the actor and again for those that name its
# subject sets. Past it the relations are learnt by name (``_actor_profile``).
_PROFILE_ROWS = 1000
# The most subject sets whose relations a profile learns by name.
_PROFILE_SETS = 64
_RESOURCE_WIRE = Marker("resource wire id")
# Prepared policies and declared generic targets each have their own entry bound.
_METADATA_ENTRIES = 512
# The most literal identities a scoped read is bounded to; a longer list uses
# the general scope (the size crossover, and the vendors' bind limits).
_CANDIDATE_LIMIT = 256
# Per-row probes have a different default-JIT crossover from identity slots.
# Four leaves headroom for recursive field paths; parent lists bound fan-out
# only indirectly, so retain the measured small-prefetch exception separately.
_ROW_PROBE_LIMIT = 4
_PARENT_PROBE_LIMIT = 8
# Bound the literal content-type proof independently of candidate slot counts.
_TYPE_LITERAL_LIMIT = 256
# Items of a bulk check compiled together, and the SQL text one statement of
# their bounds may reach before it is cut.
_BULK = 50
_BULK_SQL = 64_000
_lock = RLock()


@dataclass(frozen=True, slots=True)
class _Kept:
    """One compiled statement.  ``every`` marks a gate that admits every row.

    ``reads`` are the resource types whose facts a decision of the statement
    depends on, for the decision cache (``_constant_witness``). ``arms`` is the
    number of constant arms a constant statement ORs (``_constant_arm_statement``).
    """

    body: str
    params: tuple[Any, ...]
    using: str
    every: bool = False
    reads: tuple[str, ...] = ()
    definitions: tuple[ctes.Definition, ...] = ()
    arms: int = 0
    row_labels: tuple[tuple[str, str], ...] = ()
    unanchored: bool = False
    row_size: rowscope._Size = field(default_factory=rowscope._Size)
    bound_only: bool = False
    description: dict[str, Any] | None = field(default=None, compare=False)

    def figures(self) -> dict[str, Any]:
        # Observation must not grow a template after its insertion charge.
        definitions, body = self._bind(self.params)
        physical = ctes.figures(body, definitions, connections[self.using])
        return {"description": self.description, **physical}

    @property
    def sql(self) -> str:
        return self._alone(*self._bind(self.params))[0]

    def _bind(self, values: tuple[Any, ...]) -> tuple[tuple[ctes.Definition, ...], ctes.SQL]:
        """The definitions and the body, each with its own of ``values``."""
        definitions = []
        offset = 0
        for item in self.definitions:
            stop = offset + len(item.params)
            definitions.append(replace(item, params=values[offset:stop]))
            offset = stop
        return tuple(definitions), (self.body, values[offset:])

    def _alone(
        self, definitions: tuple[ctes.Definition, ...], body: ctes.SQL, *, second: bool = False
    ) -> ctes.SQL:
        """The statement carrying its own definitions.

        The assembler orders the values: an id set written in place of its
        name binds its values there, not ahead of the statement.
        """
        sql, params = ctes.assemble(body, definitions, connections[self.using], second=second)
        return f"({sql})", params

    def render(self, bound: Iterable[Any]) -> ctes.SQL:
        definitions, body = self._bind(tuple(bound))
        if definitions and ctes.register(definitions):
            return f"({body[0]})", body[1]
        # Nothing collects id sets here, or what does names these for another binding.
        return self._alone(ctes.keep_local(definitions), body, second=ctes.embedded())


class _Candidate:
    """One identity slot of a bounded scope statement, bound when it renders."""

    __slots__ = ("index",)

    def __init__(self, index: int) -> None:
        self.index = index

    def __repr__(self) -> str:
        return f"<candidate identity {self.index}>"


_CANDIDATES = tuple(_Candidate(index) for index in range(_CANDIDATE_LIMIT))


def _candidate_slots(count: int) -> int:
    """The slots kept for a read bounded to ``count`` identities: the next power of two.

    One statement serves every count up to its slots; the spare slots repeat
    the last identity (``_Operation.bound``).
    """
    return 1 << (count - 1).bit_length()


_policies: OrderedDict[tuple[Any, ...], _Policy] = OrderedDict()
# A size entry holds only its refusal description (empty if unobserved).
# The compiled statement lives under its own key in the same bounded store.
type _Entry = _Kept | bool | dict[str, Any] | tuple[ctes.Definition, ...]
_statements: OrderedDict[tuple[Any, ...], tuple[_Entry, int]] = OrderedDict()
_statement_bytes = 0


def reset() -> None:
    """Forget every kept policy and statement (settings or registries changed)."""
    global _statement_bytes
    with _lock:
        _policies.clear()
        _statements.clear()
        _statement_bytes = 0
        _generic_types.clear()
    # What the switchable mechanisms keep is derived from a policy too (proposal 0020).
    for module, name in (("rebac.rowscope", "_built"), ("rebac.structural", "_PROOFS")):
        kept = getattr(sys.modules.get(module), name, None)
        if kept is not None:
            kept.clear()
    evaluator = current_evaluator()
    if evaluator is not None:
        # The open scope's pinned policy may predate this invalidation.
        evaluator._schema_scope.clear()


# ---------- The policy a statement is compiled for ----------


@dataclass(frozen=True)
class _Policy:
    key: tuple[int, tuple[Any, ...]]
    snapshot: SchemaSnapshot
    tagged: TaggedComposition
    effective: Schema
    program: CompileProgram
    selected_at: datetime
    caveat_deadlines: tuple[datetime, ...]
    inherited: dict[tuple[Any, ...], tuple[Key, ...]] = field(default_factory=dict)
    caveated: dict[Key, frozenset[Key]] = field(default_factory=dict)
    # Each key's constant arms (``Compiler.constant_arms``), by what an operation
    # compiles for apart from the actor's profile (``_Operation.unprofiled``).
    constant_arms: dict[tuple[Any, ...], dict[Key, tuple[Any, ...]]] = field(default_factory=dict)
    # The ordinary TRUE proof for a union, under the same policy/actor shape.
    true_unions: dict[tuple[Any, ...], dict[int, bool]] = field(default_factory=dict)
    # The path markers a predicate can see and which sets are stored-only.
    # Neither depends on the path actually taken or on an actor's grants.
    relevant: dict[Key, frozenset[Key]] = field(default_factory=dict)
    decidable_sets: dict[Key, bool] = field(default_factory=dict)
    # Resolved declarations only. Filters and generic target checks still
    # run on the statement's own rows and connection.
    fields: dict[Key, tuple[ResolvedFieldBacking, ...]] = field(default_factory=dict)
    constants: dict[Key, ResolvedConstBacking] = field(default_factory=dict)
    attributes: dict[Key, ResolvedAttributeBacking] = field(default_factory=dict)
    # The program of the effective schema, untagged, that ``lookup_subjects`` walks
    # (``_subjects_program``), built once.
    subjects: list[CompileProgram] = field(default_factory=list)
    # What a grant profile needs of the schema (``_profile_facts``), derived once.
    profiled: list[tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]] = field(
        default_factory=list
    )
    # Only structure, for the lifetime of this policy. Never reader choices.
    row_plans: dict[Key, rowscope._Plan] = field(default_factory=dict)
    # Original and lowered reach, routes, generic columns and the profile
    # keys that can affect the statement. The routes themselves are live.
    row_reach: dict[
        Key,
        tuple[
            frozenset[Key],
            tuple[str, ...],
            frozenset[rowscope.Column],
            frozenset[Key],
            frozenset[Key],
        ],
    ] = field(default_factory=dict)
    # All declared targets of a column, including other permissions. No data.
    parents: dict[models.Field[Any, Any], set[tuple[str, str]]] = field(default_factory=dict)

    def row_plan(self, key: Key) -> rowscope._Plan:
        if key not in self.program.dependencies:
            return rowscope._Plan()
        if key not in self.row_plans:
            self.row_plans[key] = rowscope._policy_plan(self.program, key)
        return self.row_plans[key]

    @property
    def schema(self) -> Schema:
        return self.tagged.schema

    @property
    def fence(self) -> tuple[tuple[datetime, bool], ...]:
        """Each deadline the statement witnesses, and whether it lies ahead."""
        return tuple((deadline, self.selected_at < deadline) for deadline in self.caveat_deadlines)


def _subjects_program(policy: _Policy) -> CompileProgram:
    """The program of the policy's effective schema, as ``lookup_subjects`` walks it.

    It is the policy's schema without the override tags its read program carries,
    built on first use and kept with the policy.
    """
    if not policy.subjects:
        policy.subjects.append(CompileProgram.build(policy.snapshot.schema))
    return policy.subjects[0]


def _schema(backend: LocalBackend) -> tuple[Schema, SchemaSnapshot]:
    snapshot = backend._schema_snapshot()
    return snapshot.schema, snapshot


def _policy(backend: LocalBackend) -> _Policy:
    from rebac.models import SchemaOverride

    _effective, snapshot = _schema(backend)
    baseline = snapshot.baseline or snapshot.schema
    # A published revision (or the digest of a manual schema) travels with
    # the template. The loaded tree's identity only partitions local caches:
    # changing an identity setting can reload the same revision.
    template_key = (
        snapshot.using,
        snapshot.revision,
        backend._schema_is_manual,
        tuple(getattr(row, "pk", None) for row in snapshot.overrides),
    )
    key = (id(baseline), template_key)
    selected_at = timezone.now()
    with _lock:
        kept = _policies.get(key)
        if (
            kept is not None
            and kept.snapshot.schema is snapshot.schema
            # A kept policy has only passed deadlines: it holds while the
            # clock stays past them.
            and all(selected_at >= deadline for deadline in kept.caveat_deadlines)
        ):
            _policies.move_to_end(key)
            return kept
    overrides, _stale = split_stale_overrides(baseline, list(snapshot.overrides))
    active = [row for row in overrides if row.expires_at is None or row.expires_at > selected_at]
    # Permission sites retain their SQL deadlines. CEL expressions cannot be
    # selected in SQL, so choose them once and witness that selection interval.
    tagged = compose_tagged(
        baseline,
        [
            row
            for row in overrides
            if row.kind != SchemaOverride.KIND_RECAVEAT
            or row.expires_at is None
            or row.expires_at > selected_at
        ],
    )
    # Every override deadline still ahead closes a prepared scope: a scope pinned
    # before it selects nothing after it, until it is built again with the new
    # policy. A passed deadline is settled in the composition, except that a
    # recaveat chose its expression by the application clock, so the statement
    # witnesses that the database clock has passed it too.
    ahead = {
        row.expires_at
        for row in overrides
        if row.expires_at is not None and row.expires_at > selected_at
    }
    chosen = {
        row.expires_at
        for row in overrides
        if row.kind == SchemaOverride.KIND_RECAVEAT
        and row.expires_at is not None
        and row.expires_at <= selected_at
    }
    deadlines = tuple(sorted(ahead | chosen))
    policy = _Policy(
        key,
        snapshot,
        tagged,
        compose_tagged(baseline, active).schema,
        CompileProgram.build(tagged.schema, tagged=tagged),
        selected_at,
        deadlines,
    )
    if not ahead:
        # A deadline ahead will change a prebuilt scope's composition, so a
        # policy with one is prepared afresh at each construction boundary.
        with _lock:
            _policies[key] = policy
            while len(_policies) > _METADATA_ENTRIES:
                _policies.popitem(last=False)
    return policy


class _StatementNow(Expression):
    def as_sql(self, compiler: Any, connection: Any) -> Any:
        return Value(ctes.statement_now(), output_field=models.DateTimeField()).as_sql(
            compiler, connection
        )


def _fence(
    policy: _Policy,
    *,
    backend: LocalBackend,
    using: str,
    parametric: bool,
    tables: set[str] | None = None,
) -> models.QuerySet[Any]:
    """Close a prepared predicate when its policy revision or deadline changes."""

    snapshot = policy.snapshot
    rows = SchemaGeneration.objects.using(using).filter(pk=1)
    if snapshot.revision is None:
        return rows.none()
    if backend._schema_is_manual:
        current: Expression = (
            _Param(_MANUAL_REVISION, models.CharField())
            if parametric
            else Value(backend._manual_schema_revision())
        )
        rows = rows.filter(Exact(Value(snapshot.revision), current))
    else:
        rows = rows.filter(revision=snapshot.revision)
    now = clock() if parametric else _StatementNow(output_field=models.DateTimeField())
    for deadline, ahead in policy.fence:
        at = Value(deadline, output_field=models.DateTimeField())
        rows = rows.filter(LessThan(now, at) if ahead else GreaterThanOrEqual(now, at))
    if ctes.counts_cte_copies(connections[using]):
        # Plain roots and writes assemble each scope alone. Even a small fence
        # can follow a scope past the vendor's CTE expansion limit, so use the
        # table directly at every size, independently of id-set expansion.
        return rows
    # The name identifies the policy fence, not its actor or permission. Its
    # body stays Django's and is compiled by the statement collector, so a
    # non-parametric deadline still samples the executing statement's clock.
    key = ctes.signature("", (using, backend._schema_is_manual, snapshot.revision, policy.fence))
    if tables is None:
        tables = table_names()
    elif not tables:
        tables.update(table_names())
    fence = CTE(rows, name=safe_name("rebac_fence_" + key.hex()[:16], tables))
    return ctes.attach(fence.queryset().using(using), (), fence=(fence, key))


# ---------- Kept statements ----------


class _Sql(Expression):
    """``EXISTS`` over kept SQL, bound inside its executing statement's collector."""

    def __init__(self, kept: _Kept, operation: _Operation, resource_id: str | None = None) -> None:
        super().__init__(output_field=models.BooleanField())
        self.kept = kept
        self.operation = operation
        self.resource_id = resource_id

    @cached_property
    def identity(self) -> tuple[Any, ...]:
        # Keep the template and its bindings, without sampling the statement
        # clock or the backend's live manual revision just to hash a probe.
        template = self.kept._bind(tuple(map(ctes._parameter, self.kept.params)))
        return (
            type(self),
            template,
            self.operation.backend,
            self.operation.shape,
            self.operation.actor,
            self.resource_id,
        )

    def as_sql(self, compiler: Any, connection: Any) -> tuple[str, tuple[Any, ...]]:
        sql, params = self.kept.render(self.operation.bound(self.kept.params, self.resource_id))
        return f"EXISTS {sql}", params


@dataclass(frozen=True, slots=True)
class _Profile:
    """Refresh the reference keys, the past-bound subjects and their answers together."""

    keys: frozenset[Key]
    named: Q | None = field(default=None, compare=False)
    kinds: dict[Key, bool] = field(default_factory=dict, compare=False)

    def probe(self, operation: _Operation, questions: set[Key]) -> None:
        missing = tuple(sorted(questions.difference(self.kinds)))
        if not missing or self.named is None:
            return
        answers = _profile_probes(operation.using, self.named, missing)
        if counts := _counting(operation.using):
            for pair in missing:
                counts._fact(
                    "kinds", operation.policy.snapshot.revision, str(operation.actor), pair
                )
        if answers is not None:
            self.kinds.update(zip(missing, answers, strict=True))


@dataclass(frozen=True)
class _Operation:
    """What one statement is compiled for: a policy and an actor."""

    backend: LocalBackend
    policy: _Policy
    actor: SubjectRef
    using: str
    context: Mapping[str, Any] | None
    shape: tuple[Any, ...]
    actor_shape: ActorShape
    _verdicts: dict[Key, CaveatVerdicts] = field(default_factory=dict)
    # Table names for collision checks, shared by sizing, emission and the fence.
    tables: set[str] = field(default_factory=set)
    grants: _Profile | None = None
    # ``shape`` without the profile: what every actor of this shape shares.
    unprofiled: tuple[Any, ...] = ()
    constraint: bool = False

    @property
    def profile(self) -> frozenset[Key] | None:
        """The compiler only ever sees the reference keys."""
        return self.grants.keys if self.grants is not None else None

    def present_types(
        self, columns: Iterable[models.Field[Any, Any]], *, probe: bool = False
    ) -> dict[models.Field[Any, Any], tuple[tuple[str, str], ...] | None]:
        """Eligible columns only. None names a question still to be asked."""
        from rebac import snapshot, watch

        evaluator = current_evaluator()
        if evaluator is None:
            return {}
        identity = snapshot._identity(self.using)
        found: dict[models.Field[Any, Any], tuple[tuple[str, str], ...] | None] = {}
        for column in columns:
            key = self.using, column, self.policy.key
            generation = watch._column_generation(self.using, column)
            observation = evaluator._present_types.get(key)
            if observation is not None:
                if observation[:2] == (generation, identity):
                    found[column] = observation[2]
                    continue
                del evaluator._present_types[key]
            if generation is None:
                continue
            if not probe:
                found[column] = None
                continue
            if not self.policy.parents:
                declarations: dict[models.Field[Any, Any], set[tuple[str, str]]] = {}
                watch.generic_columns(self.policy.schema, parents=declarations)
                self.policy.parents.update(declarations)
            declared = tuple(sorted(self.policy.parents[column]))
            answer = _parent_types(self.using, column, declared)
            if counts := _counting(self.using):
                counts._fact(
                    "present-types",
                    self.policy.snapshot.revision,
                    column.model._meta.label_lower,
                    column.attname,
                )
            evaluator._present_types[key] = generation, identity, answer
            found[column] = answer
        return found

    @classmethod
    def begin(
        cls,
        backend: LocalBackend,
        actor: SubjectRef,
        using: str,
        context: Mapping[str, Any] | None = None,
        policy: _Policy | None = None,
        *,
        fresh: bool = False,
        use_profile: bool = True,
        constraint: bool = False,
    ) -> _Operation:
        policy = policy if policy is not None else _policy(backend)
        grants = (
            _actor_profile(backend, actor, using, fresh=fresh, policy=policy)
            if use_profile
            else None
        )
        subject = actor_shape(policy.program, actor, using)
        _, template_key = policy.key
        unprofiled = (
            template_key,
            # A statement's fence carries the policy's deadlines: a policy
            # selected on the other side of one compiles its own statement.
            policy.fence,
            subject,
            using,
            connections[using].vendor,
            app_settings.REBAC_DEPTH_LIMIT,
            active_relationship_model()._meta.label_lower,
            constraint,
        )
        return cls(
            backend,
            policy,
            actor,
            using,
            context,
            # A statement compiled for a profile serves every actor with it.
            (*unprofiled, grants.keys if grants is not None else None),
            subject,
            grants=grants,
            unprofiled=unprofiled,
            constraint=constraint,
        )

    def verdicts(self, key: Key) -> CaveatVerdicts:
        found = self._verdicts.get(key)
        if found is None:
            caveated = self.policy.caveated.get(key)
            if caveated is None:
                caveated = self.policy.caveated[key] = caveated_relations(self.policy.schema, key)
            found = self._verdicts[key] = CaveatVerdicts.prepare(
                self.policy.schema,
                key,
                context=self.context,
                using=self.using,
                caveated=caveated,
                actors=(self.actor,) if self.actor.subject_id else None,
                program=self.policy.program,
            )
        return found

    def adopt(self, key: Key, verdicts: CaveatVerdicts) -> None:
        """Use verdicts for the same key/context prepared for a union including this actor."""
        self._verdicts[key] = verdicts

    def compiler(
        self,
        verdicts: CaveatVerdicts,
        *,
        parametric: bool = True,
        point: PointRow | None = None,
        fold: Key | None = None,
        witnessed: frozenset[Key] = frozenset(),
        covered: frozenset[Key] = frozenset(),
        answers: Mapping[tuple[str, str, str], bool] | None = None,
        actor_identity: ActorOperands | None = None,
        even_exclusion_facts: bool = False,
        subject_set_constraints: bool = True,
    ) -> Compiler:
        return Compiler(
            self.policy.schema,
            self.actor,
            self.using,
            tagged=self.policy.tagged,
            verdicts=verdicts,
            program=self.policy.program,
            operation=self,
            parametric=parametric,
            point=point,
            fold=fold,
            witnessed=witnessed,
            covered=covered,
            answers=answers,
            profile=self.profile,
            arm_memo=self.policy.constant_arms.setdefault((self.unprofiled, parametric), {}),
            true_unions=self.policy.true_unions.setdefault((self.unprofiled, parametric), {}),
            fence=self.policy.fence,
            actor_identity=actor_identity,
            even_exclusion_facts=even_exclusion_facts,
            subject_set_constraints=subject_set_constraints,
            constraint=self.constraint,
        )

    def gate(self, *, parametric: bool = True) -> models.QuerySet[Any]:
        return _fence(
            self.policy,
            backend=self.backend,
            using=self.using,
            parametric=parametric,
            tables=self.tables,
        )

    def _kept(
        self,
        full: tuple[Any, ...],
        limits: rowscope._Size | None = None,
    ) -> _Kept | bool | None:
        index = self.policy.key, full
        with _lock:
            entry = _statements.get(index)
            if entry is None:
                return None
            kept, _ = entry
            assert isinstance(kept, (_Kept, bool))
            if limits is not None and isinstance(kept, _Kept) and kept.row_size.exceeds(limits):
                return None
            _statements.move_to_end(index)
            if counts := _counting(self.using):
                counts._statements["hits"] += 1
            return kept

    def _definitions(
        self,
        compiler: Compiler,
        model: type[models.Model],
        identity: str,
        memo: tuple[Any, ...],
    ) -> tuple[tuple[Any, ...], tuple[ctes.Definition, ...], str]:
        """A named target's key and ordered definitions, or why it must stay local."""
        if compiler.shape.relation:
            return (), (), "subject-set"
        if self.constraint or compiler._wildcard_constraint:
            return (), (), "wildcard-constraint"
        if self.context is not None:
            return (), (), "context"
        if not getattr(compiler.verdicts, "empty", False):
            return (), (), "verdicts"
        if compiler.actor_identity is not None or not compiler.parametric:
            return (), (), "binding"
        if compiler.profile is None:
            return (), (), "unprofiled"
        if compiler._sizing:
            return (), (), "sizing"
        key, at, *state = memo
        if key not in self.policy.caveated:
            self.policy.caveated[key] = caveated_relations(self.policy.schema, key)
        if self.policy.caveated[key]:
            return (), (), "caveat"
        reach = self.policy.relevant[key]
        if not compiler._fixed_probes.isdisjoint(reach):
            return (), (), "fixed-memo"
        if not self.policy.program.stored_sets.isdisjoint(reach):
            # The local closure name and its seeds belong to _set_components.
            return (), (), "set-closure"
        fold = compiler._fold
        # A fold can own a disjunct of a same-type alias in the subtree.
        if fold and not any(node[0] == fold[0] for node in reach):
            fold = None
        full = (
            "definition",
            *self.unprofiled,
            key,
            (model._meta.label_lower, identity, at.key.model._meta.label_lower, at.key.name),
            *state,  # bound, normalized path, depth, polarity, convergence and point state
            "named",
            compiler.even_exclusion_facts,
            compiler.subject_set_constraints,
            tuple((*q, answer) for q, answer in sorted(compiler.answers.items()) if q[:2] in reach),
            fold,
            compiler.witnessed.intersection(reach),
            # A covered target folds to its link only for the deciding actor.
            compiler.covered.intersection(reach),
            compiler.profile.intersection(reach),
        )
        index = self.policy.key, full
        with _lock:
            entry = _statements.get(index)
            if entry is None:
                return full, (), ""
            definitions, _ = entry
            assert isinstance(definitions, tuple)
            _statements.move_to_end(index)
            return full, definitions, ""

    def statement(
        self,
        key: tuple[Any, ...],
        verdicts: CaveatVerdicts,
        build: Callable[
            [],
            models.QuerySet[Any]
            | bool
            | tuple[models.QuerySet[Any], bool | Literal["bound"]]
            | tuple[models.QuerySet[Any], bool, tuple[str, ...]]
            | tuple[models.QuerySet[Any], bool, tuple[str, ...], int],
        ],
        *,
        allow_keep: bool = True,
        lowered: rowscope._Keys | None = None,
    ) -> _Kept | bool:
        """Compile SQL, kept when its only varying values are bound parameters.

        ``build`` returns the statement's root (``Compiler.statement``).
        A scope can mark its predicate as a false PostgreSQL planning
        bound. Keep the SQL and let the consuming root decide dispatch.
        """
        # A statement can be kept when nothing in it varies but the actor's
        # id, the clock and its candidate identities: that is, when it
        # carries no caveat verdict list.
        keep = allow_keep and verdicts.empty
        full = (
            (*self.unprofiled, "lowered", lowered.inputs, *key)
            if lowered is not None
            else (*self.shape, *key)
        )
        if keep and (kept := self._kept(full)) is not None:
            return kept
        counts = _counting(self.using)
        # Building a template is not part of the SQL statement currently
        # embedding it. In particular, its actor placeholders must not become
        # that outer statement's CTE definitions.
        with ctes.isolated():
            if counts is not None:
                counts._statements["builds"] += 1
            built = build()
        compiled: _Kept | bool
        if isinstance(built, bool):
            compiled = built
        else:
            rows, every, *extra = built if isinstance(built, tuple) else (built, False)
            query = rows.query.clone()
            # Parenthesised, to embed; a set of ids has no order.
            query.subquery = True
            query.clear_ordering(force=True)
            compiler = query.get_compiler(using=self.using)
            try:
                with ctes.collecting() as collected:
                    body, body_params = compiler.as_sql()
                definitions = tuple(collected.definitions.values())
            except EmptyResultSet:
                # No row can satisfy it: an unpublished policy, or a
                # condition Django proves empty.
                compiled = False
            else:
                compiled = _Kept(
                    body,
                    (*[param for item in definitions for param in item.params], *body_params),
                    self.using,
                    every is True,
                    cast(tuple[str, ...], extra[0]) if extra else (),
                    definitions=definitions,
                    arms=cast(int, extra[1]) if len(extra) > 1 else 0,
                    bound_only=every == "bound",
                    row_labels=lowered.arms if lowered is not None else (),
                    unanchored=lowered is not None and lowered.unanchored,
                    row_size=lowered.size if lowered is not None else rowscope._Size(),
                    description=lowered.description() if lowered is not None else None,
                )
        if keep:
            self._remember(full, compiled)
        return compiled

    def _remember(self, full: tuple[Any, ...], compiled: _Entry) -> None:
        global _statement_bytes
        # Follow the frozen template and its containers, stopping at
        # placeholders and ORM objects. Statement keys share their contents.
        # Definition parameters also appear in the flattened parameter tuple.
        index = self.policy.key, full
        size = getsizeof(index) + getsizeof(full)
        pending: list[Any] = [compiled]
        if isinstance(compiled, tuple):
            # The projected profile, path and pins belong to this definition.
            # The operation's unprofiled shape is shared policy metadata.
            pending.extend(full[1 + len(self.unprofiled) :])
        seen: set[int] = set()
        while pending:
            part = pending.pop()
            if id(part) in seen:
                continue
            seen.add(id(part))
            size += getsizeof(part)
            if isinstance(part, (_Kept, ctes.Definition)):
                for member in fields(part):
                    pending.append(getattr(part, member.name))
            elif isinstance(part, (tuple, list, set, frozenset)):
                pending.extend(part)
            elif isinstance(part, dict):
                pending.extend(part)
                pending.extend(part.values())

        with _lock:
            budget = app_settings.REBAC_KEPT_STATEMENT_BYTES
            counts = _counting(self.using)
            if size > budget:
                if counts is not None:
                    counts._statements["oversized"] += 1
            else:
                # A concurrent build or a completed refusal can replace an entry.
                previous = _statements.pop(index, None)
                if previous is not None:
                    _statement_bytes -= previous[1]
                _statements[index] = compiled, size
                _statement_bytes += size
            # A smaller budget applies even if this entry didn't fit on its own.
            while _statement_bytes > budget:
                _, (_, removed) = _statements.popitem(last=False)
                _statement_bytes -= removed
                if counts is not None:
                    counts._statements["evictions"] += 1

    def bound(
        self,
        params: Iterable[Any],
        resource_id: str | None = None,
        candidates: tuple[Any, ...] = (),
    ) -> list[Any]:
        result: list[Any] = []
        for param in bind(params, self.actor, connections[self.using]):
            if param is _MANUAL_REVISION:
                result.append(self.backend._manual_schema_revision())
            elif param is _RESOURCE_WIRE:
                result.append(resource_id)
            elif type(param) is _Candidate:
                # A spare slot repeats the last identity.
                result.append(candidates[min(param.index, len(candidates) - 1)])
            else:
                result.append(param)
        return result


# ---------- The actor's grant profile ----------


def _profile_generations(
    aliases: Iterable[str], *, fresh: bool = False
) -> tuple[int | None, int | None]:
    """Generations for reusing and retaining a narrowing fact, respectively.

    The caller keys by policy. Freshness prevents reuse, but a fresh result
    can still be kept. This thread's uncommitted writes prevent both; an open
    transaction with no such writes does not. The profile supplies its single
    read alias; reach preparation supplies every alias involved in its probe.
    """
    from rebac.backends import local

    generation = local._relationship_generation
    volatile = any(local.uncommitted_relationship_writes(alias) for alias in sorted(set(aliases)))
    kept = None if volatile else generation
    return None if fresh else kept, kept


def _actor_profile(
    backend: LocalBackend,
    actor: SubjectRef,
    using: str,
    *,
    fresh: bool = False,
    policy: _Policy | None = None,
) -> _Profile | None:
    """The stored relation keys ``actor`` can hold, decided once per evaluator scope.

    A key is in the profile when a relationship row of it names the actor, a
    wildcard of the actor's type, or a stored subject set the actor is in.
    Expiry and caveats are not read, so the profile is a superset of what the
    actor holds: an arm outside it cannot match, and one inside it is compiled
    and evaluated as ever. It is read again after a library relationship write
    (``mark_relationships_changed``); a row written by anything else is missed
    until the scope ends, which can only leave rows out (proposal 0019).

    Reading it costs the same however many rows name the actor
    (``_read_profile``). Past ``_PROFILE_ROWS`` rows the profile names a
    relation on every type, ``(PROFILE_ANY, relation)``: wider, never narrower.

    ``None`` leaves every arm compiled: outside an evaluator scope, for an
    actor that is a subject set, anonymous or without an id, and for one in
    more than ``_PROFILE_SETS`` subject sets whose rows pass the bound.
    ``fresh`` reads the rows now, whatever the scope kept.
    """
    if not app_settings.REBAC_ACTOR_PROFILES:
        return None
    evaluator = current_evaluator()
    if evaluator is None:
        return None
    if actor.optional_relation or not actor.subject_id or is_anonymous_actor(actor):
        return None
    policy = policy if policy is not None else _policy(backend)
    relationships = active_relationship_model()
    # The subject sets followed and the relations named are the policy's.
    key = (id(backend), using, relationships._meta.label_lower, actor, policy.key)
    reuse, keep = _profile_generations((using,), fresh=fresh)
    found = evaluator._profiles.get(key)
    if reuse is not None and found is not None and found[0] == reuse:
        return found[1]
    profile = _read_profile(policy, actor, using)
    if keep is not None:
        evaluator._profiles[key] = (keep, profile)
    return profile


def _profile_facts(policy: _Policy) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """What a grant profile needs of the policy's schema.

    The resource types and the relation names that an allowed subject set
    names (``auth/group#member``), and the names of the relations that can
    hold stored rows: every relation but a field-backed or constant one.
    """
    if not policy.profiled:
        set_types: set[str] = set()
        set_names: set[str] = set()
        stored: set[str] = set()
        for definition in policy.schema.definitions:
            for relation in definition.relations:
                if not isinstance(relation.backing, (FieldBinding, ConstBinding, LineageBinding)):
                    stored.add(relation.name)
                for allowed in relation.allowed_subjects:
                    if allowed.relation:
                        set_types.add(allowed.type)
                        set_names.add(allowed.relation)
        policy.profiled.append(
            (tuple(sorted(set_types)), tuple(sorted(set_names)), tuple(sorted(stored)))
        )
    return policy.profiled[0]


def _read_profile(policy: _Policy, actor: SubjectRef, using: str) -> _Profile | None:
    """Read ``actor``'s grant profile at a cost that does not grow with its rows.

    One statement reads at most ``_PROFILE_ROWS + 1`` rows that name the actor
    or a wildcard of its type, and as many that name a subject set the actor is
    in, and counts them by key. The sets are the closure of the actor's
    memberships over the relations the schema allows as subject sets, so a row
    is never probed as a set it cannot be.

    Where a part stops at the bound, its rows are not all read, and a second
    statement asks, for each relation name that can hold stored rows, whether
    one row of that name names the subject: one index probe per name. The
    profile then holds that name on every type. Such a part of an actor in more
    sets than ``_PROFILE_SETS`` gives no profile. A policy with no relation
    that can hold stored rows has no name to ask about: its profile is the
    first statement's keys.

    A consumer that writes a relationship for each record a user creates gives
    its users as many rows as they have created records. Reading every row
    cost 240 ms for 100,000 of them.
    """
    set_types, set_names, stored = _profile_facts(policy)
    rows = cast(Any, active_relationship_model().objects.using(using)).wire_projection()
    direct = rows.filter(
        subject_type=actor.subject_type,
        subject_relation="",
        subject_id__in=(actor.subject_id, "*"),
    ).order_by()
    columns = ("_rebac_part", "resource_type", "relation")
    tables = table_names()

    def part(value: int) -> Value:
        return Value(value, output_field=models.IntegerField())

    def plain(cte: CTE) -> models.QuerySet[Any]:
        # The CTE's own columns: not the relationship model's wire translation.
        selected = cte.queryset()
        return models.QuerySet(model=selected.model, query=selected.query, using=using)

    def sets_cte() -> CTE:
        member = {"resource_type__in": set_types, "relation__in": set_names}
        fields = ("resource_type", "resource_id", "relation")
        seed = direct.filter(**member).values(*fields)

        def body(cte: CTE) -> models.QuerySet[Any]:
            step = (
                cte.join(
                    rows,
                    subject_type=cte.col.resource_type,
                    subject_id=cte.col.resource_id,
                    subject_relation=cte.col.relation,
                )
                .filter(**member)
                .order_by()
                .values(*fields)
            )
            return cast(models.QuerySet[Any], seed.union(step))

        return ctes.recursive(body, name=safe_name("rebac_profile_sets", tables), using=using)

    # Its own statements: not definitions of the one being compiled around them.
    with ctes.isolated():
        own = CTE(
            direct.annotate(_rebac_part=part(0)).values(*columns)[: _PROFILE_ROWS + 1],
            name=safe_name("rebac_profile", tables),
        )
        definitions = samples = [own]
        if set_names:
            sets = sets_cte()
            through = CTE(
                sets.join(
                    rows,
                    subject_type=sets.col.resource_type,
                    subject_id=sets.col.resource_id,
                    subject_relation=sets.col.relation,
                )
                .order_by()
                .annotate(_rebac_part=part(1))
                .values(*columns)[: _PROFILE_ROWS + 1],
                name=safe_name("rebac_profile_through", tables),
            )
            definitions, samples = [sets, own, through], [own, through]
        counted = [
            plain(sample)
            .values(*columns)
            .annotate(_rebac_rows=Count("relation"))
            .values_list(*columns, "_rebac_rows")
            for sample in samples
        ]
        select = counted[0] if len(counted) == 1 else counted[0].union(*counted[1:], all=True)
        keys: set[Key] = set()
        read = {0: 0, 1: 0}
        for which, resource_type, relation, count in with_cte(*definitions, select=select):
            keys.add((str(resource_type), str(relation)))
            read[int(which)] += int(count)
        if not stored:
            # No relation of the policy can hold stored rows: past the bound there is
            # no name to probe, and the profile is what was read.
            return _Profile(frozenset(keys))
        named = Q()
        if read[0] > _PROFILE_ROWS:
            named |= Q(subject_type=actor.subject_type, subject_id__in=(actor.subject_id, "*"))
        if read[1] > _PROFILE_ROWS:
            every = sets_cte()
            listed = plain(every).values_list("resource_type", "resource_id")
            reached = list(with_cte(every, select=listed[: _PROFILE_SETS + 1]))
            if len(reached) > _PROFILE_SETS:
                return None
            by_type: dict[str, list[str]] = {}
            for resource_type, resource_id in reached:
                by_type.setdefault(str(resource_type), []).append(str(resource_id))
            for resource_type, ids in sorted(by_type.items()):
                named |= Q(subject_type=resource_type, subject_id__in=sorted(set(ids)))
        if named:
            answers = _profile_probes(using, named, tuple((PROFILE_ANY, name) for name in stored))
            if answers is None:
                return None
            keys.update(
                (PROFILE_ANY, name) for name, held in zip(stored, answers, strict=True) if held
            )
    return _Profile(frozenset(keys), named or None)


def _profile_probes(using: str, named: Q, questions: tuple[Key, ...]) -> tuple[bool, ...] | None:
    """One EXISTS per name or pair, with the same past-bound subject condition.

    Any subject relation: the first row answers. Wider than the subject,
    never narrower. Even during a render these are independent statements.
    """
    rows = cast(Any, active_relationship_model().objects.using(using)).wire_projection()
    root = SchemaGeneration.objects.using(using).filter(pk=1).order_by()
    with ctes.isolated():
        probes = {
            f"rebac_profile_{index}": Exists(
                rows.filter(
                    named,
                    relation=name,
                    **({} if type_ == PROFILE_ANY else {"resource_type": type_}),
                ).order_by()
            )
            for index, (type_, name) in enumerate(questions)
        }
        # All columns have the same shape. For very wide reaches let Django
        # size a column, reserving one bind for the singleton. PostgreSQL's
        # target list is limited to 1664 columns.
        width = 1664
        limit = connections[using].features.max_query_params or 65_535
        if len(probes) * (2 * _PROFILE_SETS + 8) >= limit:
            sample = root.annotate(probe=probes["rebac_profile_0"]).values("probe")
            _, params = sample.query.get_compiler(using=using).as_sql()
            width = min(width, max(1, (limit - 1) // (len(params) - 1)))
        answers: list[bool] = []
        for batch in batched(probes, width, strict=False):
            selected = root.annotate(**{name: probes[name] for name in batch}).values_list(*batch)
            row = next(iter(selected), None)
            if row is None:
                return None
            answers.extend(row)
        return tuple(answers)


def _model_at(model: type[models.Model]) -> At:
    identity = resource_id_attr(model)
    _, identity_field = model_identity_fields(model, identity)
    resource_type = model_resource_type(model)
    if resource_type is None:
        raise ValueError(f"{model.__name__} has no REBAC resource type")
    return At(resource_type, F(identity), identity_field, True, candidates=True)


# ---------- Constant arms ----------


def _constant_statement(operation: _Operation, key: Key) -> _Kept | bool:
    """The policy fence where one of ``key``'s constant arms holds, as SQL.

    ``False`` when ``key`` has none to witness (``Compiler.constant_arms``).
    When it holds, the actor holds ``key`` on every object of its type, so it
    is kept as a gate that admits every row; its ``reads`` are the types the
    constant arms name, and ``arms`` their number.
    """
    verdicts = operation.verdicts(key)

    def build() -> bool | tuple[models.QuerySet[Any], bool, tuple[str, ...], int]:
        compiler = operation.compiler(verdicts)
        condition = compiler.constant(key)
        if is_false(condition) or is_true(condition):
            # Nothing to witness: a constant arm that holds outright makes the
            # policy's own statement the fence alone.
            return False
        rows = compiler.statement(operation.gate().filter(condition).values("pk"))
        return rows, True, compiler.constant_types(key), len(compiler.constant_arms(key))

    return operation.statement(("constant", key), verdicts, build)


def _covering_statement(operation: _Operation, key: Key) -> _Kept | bool:
    """The policy fence alone, for an actor whose witnessed grant covers ``key``.

    The witnesses were decided once in this evaluator scope
    (``scope_expression``); the statement reads no grant, so a revocation
    applies from the next evaluator scope.
    """
    return operation.statement(
        ("covered",), operation.verdicts(key), lambda: (operation.gate().values("pk"), True)
    )


def _constant_arm_statement(operation: _Operation, key: Key, index: int) -> _Kept | bool:
    """``key``'s constant arm ``index`` alone, as a witness statement.

    An arm reads only the fixed object it names, so the keys whose arms reach
    the same objects compile the same SQL and share one witness answer.
    ``False`` when the arm cannot hold.
    """
    verdicts = operation.verdicts(key)

    def build() -> bool | tuple[models.QuerySet[Any], bool, tuple[str, ...]]:
        compiler = operation.compiler(verdicts)
        arm = compiler.constant_arms(key)[index]
        condition = compiler.constant(key, arm)
        if is_false(condition):
            return False
        gate = operation.gate()
        rows = gate if is_true(condition) else compiler.statement(gate.filter(condition))
        return rows.values("pk"), True, compiler.constant_types(key, arm)

    return operation.statement(("constant", key, index), verdicts, build)


def _constant_target_statement(
    operation: _Operation, root: Key, question: tuple[str, str, str]
) -> _Kept | bool:
    """A fixed-target question, with the root's verdicts and the policy fence.

    Its own kept key also covers nested and filtered occurrences, which have
    no index in ``constant_arms``. Equivalent untagged own-arm probes compile
    the same SQL/parameters and therefore share the witness batch's answer.
    """
    verdicts = operation.verdicts(root)

    def build() -> bool | tuple[models.QuerySet[Any], bool, tuple[str, ...]]:
        compiler = operation.compiler(verdicts)
        condition = compiler.constant_target(question)
        if is_false(condition):
            return False
        gate = operation.gate()
        rows = gate if is_true(condition) else compiler.statement(gate.filter(condition))
        return rows.values("pk"), True, (question[0],)

    return operation.statement(("constant-target", question), verdicts, build)


def _probe_root(using: str) -> models.QuerySet[SchemaGeneration]:
    """A probe executes its own statement, even during another one's compilation."""
    return ctes.share_id_sets(SchemaGeneration.objects.using(using).filter(pk=1))


def _constant_witness(
    operation: _Operation, key: Key, *, recheck: bool = False, fresh: bool = False
) -> bool | None:
    """Whether the actor holds one of ``key``'s constant arms, inside an evaluator scope.

    The evaluator remembers the answer for the scope
    (``PermissionEvaluator._constant_witness_batch``):

    - ``True`` when the actor holds one, decided by the witness statement now,
      or remembered where the decision cache may keep a decision about every
      type the arms name (``rebac.evaluator._backend_cache_key``), ``fresh``
      (a per-call consistency requirement) is not set and ``recheck`` is not.
      It only chooses a statement that evaluates the arms again when it runs.
    - ``False`` when it holds none and the answer may be kept under the same
      rules: a scope may then leave the arms out (``_scope_statement``).
    - ``None`` when it holds none but the answer may not be kept: the policy's
      statement, which evaluates the arms itself, is read, and a remembered
      ``None`` costs no statement. Also outside an evaluator scope, under a
      caveat context, and when ``key`` has no constant arm beside its other
      arms.
    """
    return _constant_witnesses(operation, (key,), recheck=recheck, fresh=fresh)[0][0]


def _constant_witnesses(
    operation: _Operation,
    keys: tuple[Key, ...],
    *,
    recheck: bool = False,
    fresh: bool = False,
    inherited: bool = False,
    installed: int | None = None,
    reach: Key | None = None,
    even_exclusion_facts: bool = False,
) -> tuple[tuple[bool | None, ...], dict[tuple[str, str, str], bool | None]]:
    """One Boolean per key, from its arms' witnesses: the uncached ones decided in one SELECT.

    Each constant arm is its own witness signature, so keys whose arms reach
    the same fixed objects share their answers. A key holds when one arm does,
    is ``None`` when an arm's answer may not be kept, and ``False`` otherwise.
    The own/inherited batch is decided first, exactly as without reach.
    Only a non-positive own witness needs the second batch for ``reach``;
    discovery then follows the constant arms selected by positive inherited
    choices. No questions means no second batch and an empty pinned map.
    Both batches retain their existing per-consumer reuse rules.
    ``installed`` counts the inherited keys after the own one that the
    compiler installs; later keys are decided only for covered arms.
    """
    reach_answers: dict[tuple[str, str, str], bool | None] = {}
    evaluator = current_evaluator()
    if evaluator is None or operation.context is not None:
        if reach is not None:
            reach_answers = dict.fromkeys(
                operation.policy.program.constant_questions(
                    reach, even_exclusion_facts=even_exclusion_facts
                )
            )
        return (None,) * len(keys), reach_answers
    signatures: list[tuple[str, tuple[Any, ...], SubjectRef, str]] = []
    statements: list[tuple[Hashable, tuple[Hashable, ...] | None]] = []
    compiled_arms = []
    positions: list[tuple[int, ...] | None] = []
    verdicts = operation.verdicts(keys[0] if keys else cast(Key, reach))
    for key in keys:
        # The root reaches every inherited target; its verdicts cover them.
        operation.adopt(key, verdicts)
        compiled = _constant_statement(operation, key)
        if isinstance(compiled, bool):
            positions.append(None)
            continue
        arms: list[int] = []
        for index in range(compiled.arms):
            arm = _constant_arm_statement(operation, key, index)
            if isinstance(arm, bool):
                continue
            signature = (arm.sql, arm.params, operation.actor, operation.using)
            try:
                position = signatures.index(signature)
            except ValueError:
                position = len(signatures)
                signatures.append(signature)
                generations = tuple(
                    _backend_cache_key(operation.backend, type_, operation.using)
                    for type_ in arm.reads
                )
                kept = None if fresh or None in generations else generations
                statements.append((signature, kept))
                compiled_arms.append(arm)
            arms.append(position)
        positions.append(tuple(arms))

    def decide(indices: list[int]) -> list[bool]:
        probes = [_Sql(compiled_arms[index], operation) for index in indices]
        row = next(iter(_probe_root(operation.using).order_by().values_list(*probes)), None)
        return [bool(value) for value in row] if row is not None else [False] * len(indices)

    primary = frozenset(positions[0] or ()) if inherited else frozenset()
    answers = evaluator._constant_witness_batch(
        operation.backend,
        statements,
        decide,
        recheck=recheck,
        advisory=frozenset(range(len(statements))) - primary if inherited else frozenset(),
        primary=primary,
    )

    def held(arms: tuple[int, ...] | None) -> bool | None:
        if arms is None:
            return None
        found = [answers[arm] for arm in arms]
        if True in found:
            return True
        return None if None in found or not found else False

    witnesses = tuple(held(arms) for arms in positions)
    if reach is None:
        return witnesses, reach_answers
    if witnesses and witnesses[0] is True:
        # Preserve the existing unknown map for this private caller. _Scope
        # pins none beside an own positive, and no target probe is prepared.
        return witnesses, dict.fromkeys(
            operation.policy.program.constant_questions(
                reach, even_exclusion_facts=even_exclusion_facts
            )
        )

    # These are exactly the positive choices scope_expression carries on
    # _Scope. _holds dispatches each to constant(key) at LOWER outside convergence.
    # Use the returned decisions under the inherited keeping rule, never a
    # raw cached Boolean; other callers do not install inherited choices.
    decided: dict[Key, tuple[PermExpr, ...]] = {}
    end = len(keys) if installed is None else 1 + installed
    if inherited and True in witnesses[1:end]:
        compiler = operation.compiler(verdicts)
        decided = {
            key: compiler.constant_arms(key)
            for key, witness in zip(keys[1:end], witnesses[1:end], strict=True)
            if witness is True
        }
    questions = operation.policy.program.constant_questions(
        reach, decided=decided, even_exclusion_facts=even_exclusion_facts
    )
    if not questions:
        return witnesses, reach_answers
    reach_answers = dict.fromkeys(questions)

    # The first batch is finished. The reach batch may reuse its current
    # answers from the evaluator, without changing either retention rule.
    signatures.clear()
    statements.clear()
    compiled_arms.clear()
    retention: dict[int, tuple[tuple[Hashable, ...] | None, tuple[Hashable, ...] | None]] = {}
    question_positions: dict[tuple[str, str, str], int] = {}
    reuse, keep = _profile_generations(
        (
            operation.using,
            operation.policy.snapshot.using or SchemaDefinition.objects.db,
            operation.backend._check_alias(),
        ),
        fresh=fresh,
    )
    policy_key = (operation.policy.key, operation.policy.fence)
    live_types = operation.backend._schema_facts(operation.policy.snapshot).live_types
    assert live_types is not None
    for question in questions:
        probe = _constant_target_statement(operation, reach, question)
        if isinstance(probe, bool):
            # A compile-time false needs no reach choice: the ordinary
            # compiler and _left_out retain its existing planning size.
            continue
        signature = (probe.sql, probe.params, operation.actor, operation.using)
        own_generation = _backend_cache_key(operation.backend, question[0], operation.using)
        own_keep = None if fresh or own_generation is None else (own_generation,)
        reuse_key = (
            (*policy_key, reuse) if reuse is not None and question[0] not in live_types else None
        )
        keep_key = (
            (*policy_key, keep) if keep is not None and question[0] not in live_types else None
        )
        try:
            index = signatures.index(signature)
        except ValueError:
            index = len(signatures)
            signatures.append(signature)
            compiled_arms.append(probe)
            statements.append((signature, own_keep))
            retention[index] = (reuse_key, keep_key)
        else:
            # A live question still requires a fresh shared probe when a
            # different target type happens to compile the same predicate.
            if statements[index][1] != own_keep:
                statements[index] = (signature, None)
            retention[index] = (
                reuse_key if retention[index][0] == reuse_key else None,
                keep_key if retention[index][1] == keep_key else None,
            )
        question_positions[question] = index

    answers = evaluator._constant_witness_batch(
        operation.backend,
        statements,
        decide,
        reach=retention,
    )
    for question, index in question_positions.items():
        reach_answers[question] = answers[index]
    return witnesses, reach_answers


# ---------- Point checks ----------


def _point_statement(
    operation: _Operation,
    key: Key,
    which: str,
    row_types: RowTypes | None = None,
) -> _Kept | bool:
    """One bound of ``key`` at one identity, as SQL; a bool when it needs no rows.

    ``row_types`` are the row's GenericForeignKey content types, when read
    (``_row_types``): the statement is compiled and kept for them, with only
    the positive arms of those types, and re-reads them.
    """
    verdicts = operation.verdicts(key)

    def build() -> models.QuerySet[Any] | bool:
        # Bound to an ObjectRef's id, which is a string, never None.
        at = At(key[0], _Param(_RESOURCE_WIRE, models.TextField(), never_null=True), None, False)
        point = PointRow(at.ref, row_types) if row_types is not None else None
        compiler = operation.compiler(
            verdicts, point=point, subject_set_constraints=which != "subjects"
        )
        if which == "depth":
            condition = compiler.depth_unknown(key, at)
        else:
            condition = compiler.holds(
                key, at, Bound.LOWER if which == "subjects" else Bound(which)
            )
        if is_false(condition):
            return False
        if point is not None:
            condition = _and(condition, compiler.point_witness(at))
            if is_false(condition):
                return False
        rows = operation.gate()
        if is_true(condition):
            return rows.values("pk")
        return compiler.statement(rows.filter(condition).values("pk"))

    if counts := _counting(operation.using):
        counts._no_scope[*key, "other", "point"] += 1
    return operation.statement(("point", key, which, row_types), verdicts, build)


# A point row's content types: each content-type column's attname, with its value.
RowTypes = tuple[tuple[str, Any], ...]

# Declared targets per content-type column, by policy and permission.
_generic_types: OrderedDict[tuple[Any, ...], TypeChoices] = OrderedDict()


def _declared_types(policy: _Policy, key: Key) -> TypeChoices:
    """Generic targets reached on the key's own row, never another row."""
    memo = (policy.key, key)
    with _lock:
        targets = _generic_types.get(memo)
    if targets is not None:
        return targets
    definition = policy.schema.get_definition(key[0])
    reached = policy.program.reachable(key)
    found: dict[str, set[tuple[str, str]]] = {}
    for relation in definition.relations if definition is not None else ():
        if (key[0], relation.name) not in reached or not isinstance(relation.backing, FieldBinding):
            continue
        for resolved in resolve_field_backing(definition, relation):  # type: ignore[arg-type]
            if resolved.generic is not None:
                found.setdefault(resolved.type_column.attname, set()).add(resolved.target_key)
    targets = tuple((name, tuple(sorted(values))) for name, values in sorted(found.items()))
    with _lock:
        _generic_types[memo] = targets
        while len(_generic_types) > _METADATA_ENTRIES:
            _generic_types.popitem(last=False)
    return targets


def _type_columns(policy: _Policy, key: Key) -> tuple[str, ...]:
    return tuple(column for column, _ in _declared_types(policy, key))


def _parent_types(
    using: str,
    column: models.Field[Any, Any],
    declared: tuple[tuple[str, str], ...],
    *,
    indexed: bool | None = None,
) -> tuple[tuple[str, str], ...]:
    """Read one column's natural keys in one independent ORM statement."""
    opts = column.model._meta
    name = column.name
    if indexed is None:
        indexed = bool(
            getattr(column, "db_index", False)
            or column.unique
            or any(fields[0] == name for fields in opts.unique_together)
            or any(
                index.fields
                and index.fields[0].removeprefix("-") == name
                and index.condition is None
                for index in (*opts.indexes, *opts.total_unique_constraints)
            )
        )
    rows = column.model._base_manager.using(using).order_by()
    app, model = f"{name}__app_label", f"{name}__model"
    # For columns too wide for one projection use the single scan too.
    limit = connections[using].features.max_query_params or 65_535
    with ctes.isolated():
        if indexed and len(declared) <= 1664 and 3 * len(declared) + 1 <= limit:
            probes = [
                Exists(rows.filter(**{app: label, model: target})) for label, target in declared
            ]
            root = SchemaGeneration.objects.using(using).filter(pk=1).order_by()
            answers = next(iter(root.values_list(*probes)), None)
            if answers is None:
                return declared
            return tuple(key for key, yes in zip(declared, answers, strict=True) if yes)
        present = set(rows.values_list(app, model).distinct())
        return tuple(key for key in declared if key in present)


def _row_types(
    using: str,
    resource_type: str,
    columns: tuple[str, ...],
    ids: Iterable[str],
    *,
    named: bool = False,
) -> dict[str, RowTypes]:
    """The values the rows ``ids`` name have in ``columns``, read by one
    statement per 500 ids; an id that names no row has none. ``named`` joins
    the natural keys in that same read, without separate metadata queries."""
    model = model_for_resource_type(resource_type)
    if not columns or model is None or not stores_rows(model) or in_model_write(using):
        return {}
    identity = resource_id_attr(model)
    codec = identity_codec(model, identity)
    _, identity_field = model_identity_fields(model, identity)
    native = {
        identity_field.to_python(value): value
        for value in ids
        if value and codec.is_canonical(value, using=using)
    }
    rows = model._base_manager.using(using)
    selected = (
        tuple(
            f"{model._meta.get_field(column).name}__{part}"
            for column in columns
            for part in ("app_label", "model")
        )
        if named
        else columns
    )
    values = list(native)
    found: dict[str, RowTypes] = {}
    for start in range(0, len(values), 500):
        chunk = values[start : start + 500]
        for value, *row in rows.filter(**{f"{identity}__in": chunk}).values_list(
            identity, *selected
        ):
            values_row = tuple(batched(row, 2, strict=True)) if named else row
            found[native[value]] = tuple(zip(columns, values_row, strict=True))
    return found


def _present_types(declared: TypeChoices, rows: Iterable[RowTypes]) -> TypeChoices:
    """Only columns missing a declared target need a different scope template.

    NULL and undeclared types add no targets. Positive-only omission remains
    a lower bound if a row changes afterwards, so this needs no witness.
    """
    present: dict[str, set[Any]] = {column: set() for column, _ in declared}
    for row in rows:
        for column, value in row:
            present[column].add(value)
    return tuple(
        (column, tuple(target for target in targets if target in present[column]))
        for column, targets in declared
        if not set(targets) <= present[column]
    )


def _key_types(policy: _Policy, using: str, key: Key, ids: Iterable[str]) -> dict[str, RowTypes]:
    """The content types that prune ``key`` on the rows ``ids`` name."""
    return _row_types(using, key[0], _type_columns(policy, key), ids)


def _point(
    operation: _Operation,
    key: Key,
    resource_id: str,
    which: str,
    row_types: RowTypes | None = None,
) -> bool:
    """One bound of ``key`` at one identity, by one statement."""
    compiled = _point_statement(operation, key, which, row_types)
    if isinstance(compiled, bool):
        return compiled and operation.gate(parametric=False).exists()
    probe = _Sql(compiled, operation, resource_id)
    return _probe_root(operation.using).filter(Q(probe)).exists()


def _points(
    asked: Sequence[tuple[_Operation, Key, str]],
    which: str,
    types: Sequence[RowTypes | None],
) -> list[bool]:
    """One bound of several items: each a column of one statement over the generation row.

    A column is the statement ``_point`` would run for the item, with its own
    fence and witness; ``types`` are the items' row types, in order.
    """
    answers = [False] * len(asked)
    statements: list[dict[str, _Sql]] = [{}]
    size = 0
    parameter_count = 1  # The generation-row primary key in the outer query.
    parameter_limit = connections[asked[0][0].using].features.max_query_params if asked else None
    fenced: bool | None = None
    for position, (operation, key, resource_id) in enumerate(asked):
        compiled = _point_statement(operation, key, which, types[position])
        if isinstance(compiled, bool):
            if compiled:
                if fenced is None:
                    fenced = operation.gate(parametric=False).exists()
                answers[position] = fenced
        else:
            parameters = len(compiled.params)
            if statements[-1] and (
                size + len(compiled.sql) > _BULK_SQL
                or (parameter_limit is not None and parameter_count + parameters > parameter_limit)
            ):
                statements.append({})
                size = 0
                parameter_count = 1
            size += len(compiled.sql)
            parameter_count += parameters
            statements[-1][f"item{position}"] = _Sql(compiled, operation, resource_id)
    rows = _probe_root(asked[0][0].using) if asked else None
    for probes in statements:
        if not probes or rows is None:
            continue
        for row in rows.annotate(**probes).values(*probes):
            for name, held in row.items():
                answers[int(name.removeprefix("item"))] = bool(held)
    return answers


def _recursive(operation: _Operation, key: Key) -> bool:
    """Whether a recursion in reach of ``key`` leaves a depth to probe."""
    program = operation.policy.program
    return bool(program.recursive and not program.recursive.isdisjoint(program.reachable(key)))


def _point_result(
    *,
    backend: LocalBackend,
    resource: ObjectRef,
    action: str,
    actor: SubjectRef,
    context: Mapping[str, Any] | None,
    using: str,
    lower_only: bool = False,
    types: Mapping[str, RowTypes] | None = None,
    witness: bool = False,
    fresh: bool = False,
    profile_read: bool = False,
    constraint: bool = False,
) -> tuple[bool, bool, bool, _Policy]:
    """``types`` are the row types already read for the resource's id
    (``_key_types``); without them, they are read here. ``witness`` decides
    the permission's constant arms first (``_constant_witness``); ``fresh``
    keeps nothing of that decision. ``profile_read`` marks the decision made
    again after the actor's profile was read anew."""
    operation = _Operation.begin(backend, actor, using, context, fresh=fresh, constraint=constraint)
    key = resource.resource_type, action
    if witness and _constant_witness(operation, key, recheck=True, fresh=fresh):
        # Decided by its own statement just now: a lower bound.
        if counts := _counting(using):
            counts._no_scope[*key, "other", "witness"] += 1
        return True, True, False, operation.policy
    if types is None:
        types = _key_types(operation.policy, using, key, (resource.resource_id,))
    row_types = types.get(resource.resource_id)
    # Only LOWER may authorize. Subsequent probes can only return NO,
    # CONDITIONAL, or a depth error.
    if _point(operation, key, resource.resource_id, "lower", row_types):
        return True, True, False, operation.policy
    if (
        not fresh
        and not profile_read
        and operation.profile is not None
        and _actor_profile(backend, actor, using, fresh=True, policy=operation.policy)
        != operation.grants
    ):
        # A check is exact: before it answers no, the profile it was compiled
        # for is read again, and a profile that moved decides it anew. The
        # scope now keeps the profile just read.
        return _point_result(
            backend=backend,
            resource=resource,
            action=action,
            actor=actor,
            context=context,
            using=using,
            lower_only=lower_only,
            types=types,
            witness=witness,
            fresh=fresh,
            profile_read=True,
            constraint=constraint,
        )
    recursive = _recursive(operation, key)
    # The bounds differ only where a caveat or a recursion is in reach.
    if lower_only or not (recursive or not operation.verdicts(key).empty):
        return False, False, False, operation.policy
    if not _point(operation, key, resource.resource_id, "upper", row_types):
        return False, False, False, operation.policy
    deep = recursive and _point(operation, key, resource.resource_id, "depth", row_types)
    return False, True, deep, operation.policy


def _row_scope_yes(
    *,
    backend: LocalBackend,
    resource: ObjectRef,
    action: str,
    actor: SubjectRef,
    using: str,
) -> _Policy | None:
    """An own witness or an advised row scope may authorize; every miss stays a point check."""
    model = model_for_resource_type(resource.resource_type)
    if model is None or not stores_rows(model):
        return None
    identity = resource_id_attr(model)
    codec = identity_codec(model, identity)
    if not codec.is_canonical(resource.resource_id, using=using):
        return None
    key = resource.resource_type, action
    policy = _policy(backend)
    keys = rowscope.mode() == "keys"
    if keys:
        # The ordinary point check already checks the own witness. Only
        # inherited choices and reach answers can justify an extra attempt.
        if in_model_write(using) or policy.row_plan(key).reason:
            return None
        if not policy.program.inherited_targets(key) and not (
            app_settings.REBAC_CONSTANT_ARM_REACH
            and policy.program.constant_questions(
                key, even_exclusion_facts=app_settings.REBAC_EVEN_EXCLUSION_FACTS
            )
        ):
            return None
    operation = _Operation.begin(backend, actor, using, policy=policy)
    if keys:
        # This whole attempt, including its inherited batch, is optional.
        # A refused attempt goes straight to the ordinary point statement.
        reason, _ = rowscope._preflight(
            operation,
            model,
            key,
            _model_at(model),
            alias=using,
            origin="candidates",
            slots=1,
            candidate_probe=connections[using].vendor == "postgresql",
            probe=False,
            reference=lambda: operation.compiler(operation.verdicts(key)),
        )
        if reason:
            return None
    if _constant_witness(operation, key, recheck=True):
        if counts := _counting(using):
            counts._no_scope[*key, "other", "witness"] += 1
        return operation.policy
    expression = scope_expression(
        backend=backend,
        model=model,
        action=action,
        actor=actor,
        using=using,
        origin="candidates",
        exact=True,
    )
    if not isinstance(expression, _Scope):
        return None
    definition = operation.policy.schema.get_definition(key[0])
    compiler = operation.compiler(operation.verdicts(key))
    # Map the existing own-arm enumeration, not its targets' transitive reach.
    own = {
        (relation.allowed_subjects[0].type, arm.target, relation.backing.target_id)
        for arm in compiler.constant_arms(key)
        if isinstance(arm, PermArrow)
        and definition is not None
        and (relation := find_relation(definition, arm.via)) is not None
        and isinstance(relation.backing, ConstBinding)
        and len(relation.allowed_subjects) == 1
    }
    if not (expression.inherited or expression.answers.keys() - own):
        return None
    _, field = model_identity_fields(model, identity)
    candidate = field.to_python(resource.resource_id)
    native = {candidate: resource.resource_id}
    if any(
        value == candidate and allowed
        for value, allowed in _row_verdicts(model, identity, native, Q(expression), using)
    ):
        return operation.policy
    return None


@schema_operation
def check(
    *,
    backend: LocalBackend,
    resource: ObjectRef,
    action: str,
    actor: SubjectRef,
    context: Mapping[str, Any] | None,
    using: str,
    fresh: bool = False,
    constraint: bool = False,
) -> CheckResult:
    """The three-state answer of one point check.

    ``fresh`` is set for a call with an explicit consistency requirement: the
    evaluator keeps nothing of it (``_constant_witness``).
    """
    schema, _snapshot = _schema(backend)
    definition = schema.get_definition(resource.resource_type)
    if definition is None:
        return CheckResult.no(reason=f"unknown resource type: {resource.resource_type}")
    if (
        schema.get_permission(resource.resource_type, action) is None
        and find_relation(definition, action) is None
    ):
        return CheckResult.no(reason=f"unknown action: {resource.resource_type}#{action}")
    if not resource.resource_id:
        # A type-level arm may grant with no finite row. The empty ID is not a
        # valid resource identity, so only row-independent arms can hold there.
        if _point_result(
            backend=backend,
            resource=resource,
            action=action,
            actor=actor,
            context=context,
            using=using,
            lower_only=True,
            constraint=constraint,
        )[0]:
            return CheckResult.has()
        ids = accessible_ids(
            backend=backend,
            resource_type=resource.resource_type,
            action=action,
            actor=actor,
            context=context,
            using=using,
        )
        return CheckResult.has() if ids.exists() else _denial(schema, actor)

    from rebac.backends.local import uncommitted_relationship_writes

    policy = None
    if (
        not constraint
        and app_settings.REBAC_CHECK_ROW_SCOPE
        and current_evaluator() is not None
        and context is None
        and not fresh
        and not uncommitted_relationship_writes(using)
    ):
        policy = _row_scope_yes(
            backend=backend, resource=resource, action=action, actor=actor, using=using
        )
    if policy is not None:
        lower, upper, deep = True, True, False
    else:
        # A scope miss (including an absent row) is never a point denial.
        lower, upper, deep, policy = _point_result(
            backend=backend,
            resource=resource,
            action=action,
            actor=actor,
            context=context,
            using=using,
            witness=not constraint,
            fresh=fresh,
            constraint=constraint,
        )
    return _answer(
        lower,
        upper,
        deep,
        policy=policy,
        resource=resource,
        action=action,
        actor=actor,
        context=context,
        using=using,
        constraint=constraint,
    )


def _denial(schema: Schema, actor: SubjectRef) -> CheckResult:
    # Built-ins may grant an undeclared actor type. Diagnose a denial without
    # changing their type-independent semantics.
    reason = (
        f"unknown subject type: {actor.subject_type}"
        if not is_anonymous_actor(actor) and schema.get_definition(actor.subject_type) is None
        else None
    )
    return CheckResult.no(reason=reason)


def _answer(
    lower: bool,
    upper: bool,
    deep: bool,
    *,
    policy: _Policy,
    resource: ObjectRef,
    action: str,
    actor: SubjectRef,
    context: Mapping[str, Any] | None,
    using: str,
    constraint: bool = False,
) -> CheckResult:
    """The three-state answer of one point check from its bounds."""
    if lower:
        return CheckResult.has()
    denial = _denial(policy.schema, actor)
    if not upper or (deep and denial.reason is not None):
        return denial
    # The residual evaluator is deliberately separate from the authority:
    # only the SQL lower bound above may allow.  A reduced Boolean formula
    # reports only the caveat instances that can still change this result.
    uncertainty = residual(
        schema=policy.effective,
        resource=resource,
        action=action,
        actor=actor,
        context=context,
        using=using,
        constraint=constraint,
    )
    if uncertainty.depth_relevant or deep:
        raise PermissionDepthExceeded("Permission path exceeds REBAC_DEPTH_LIMIT")
    if uncertainty.missing:
        return CheckResult.conditional(tuple(sorted(uncertainty.missing)))
    # The metadata pass may have observed a concurrent change after the SQL
    # authority.  It cannot upgrade the result to HAS.
    return _denial(policy.schema, actor)


# ---------- Bulk checks ----------


def _bulk_context_key(context: Mapping[str, Any] | None) -> Hashable | None:
    """Group JSON contexts within one chunk, preserving scalar and container types.

    Nested mutable values still bypass the evaluator's long-lived cache. Here
    their value is used only to share preparation in the current bulk call.
    """
    scalar = _ctx_key(dict(context)) if context else ()
    if scalar is not None:
        return scalar

    def freeze(value: Any) -> Hashable:
        if type(value) in (str, bytes, bool, int, float, type(None)):
            return type(value), value
        if type(value) is list:
            return list, tuple(freeze(item) for item in value)
        if type(value) is dict and all(type(key) is str for key in value):
            return dict, tuple((key, freeze(value[key])) for key in sorted(value))
        raise TypeError("Context cannot be grouped safely")

    try:
        return "nested", freeze(dict(context or {}))
    except TypeError, RecursionError:
        return None


@schema_operation
def check_many(
    *, backend: LocalBackend, items: Sequence[CheckItem], using: str
) -> list[CheckResult]:
    """What ``check`` answers for each item, from statements the items share."""
    schema, _snapshot = _schema(backend)
    answers: dict[int, CheckResult] = {}
    points: list[int] = []
    for index, item in enumerate(items):
        resource = item.resource
        definition = schema.get_definition(resource.resource_type)
        if (
            definition is not None
            and resource.resource_id
            and (
                schema.get_permission(resource.resource_type, item.action) is not None
                or find_relation(definition, item.action) is not None
            )
        ):
            points.append(index)
        else:
            answers[index] = check(
                backend=backend,
                resource=resource,
                action=item.action,
                actor=item.subject,
                context=item.context,
                using=using,
            )
    if points:
        policy = _policy(backend)
        for chunk in batched(points, _BULK, strict=False):
            found = _check_chunk(backend, policy, [items[index] for index in chunk], using)
            answers.update(zip(chunk, found, strict=True))
    return [answers[index] for index in range(len(items))]


def _check_chunk(
    backend: LocalBackend, policy: _Policy, items: Sequence[CheckItem], using: str
) -> list[CheckResult]:
    """Share up to three probe rounds, plus preparation, for ``_BULK`` items.

    Caveats need one preparation query per permission/context and actor union.
    Profiles, row types, residuals and SQL-size splits may add statements; a
    warm flat caveated batch that fits one probe and grants every item uses two statements.
    Contexts that cannot be grouped safely retain per-operation preparation.
    """
    operations: dict[tuple[SubjectRef, Hashable], _Operation] = {}
    groups: dict[tuple[Key, Hashable], list[_Operation]] = {}
    asked: list[tuple[_Operation, Key, str]] = []
    for item in items:
        context = _bulk_context_key(item.context)
        operation = operations.get((item.subject, context)) if context is not None else None
        if operation is None:
            operation = _Operation.begin(backend, item.subject, using, item.context, policy)
            if context is not None:
                operations[item.subject, context] = operation
        key = item.resource.resource_type, item.action
        asked.append((operation, key, item.resource.resource_id))
        if context is not None:
            groups.setdefault((key, context), []).append(operation)
    for (key, _context), group in groups.items():
        caveated = policy.caveated.get(key)
        if caveated is None:
            caveated = policy.caveated[key] = caveated_relations(policy.schema, key)
        verdicts = CaveatVerdicts.prepare(
            policy.schema,
            key,
            context=group[0].context,
            using=using,
            caveated=caveated,
            actors=(operation.actor for operation in group)
            if all(operation.actor.subject_id for operation in group)
            else None,
            program=policy.program,
        )
        for operation in group:
            operation.adopt(key, verdicts)
    # The row types every bound of the chunk compiles with: one read per
    # resource type and set of columns.
    wanted: dict[tuple[str, tuple[str, ...]], set[str]] = {}
    for _operation, key, resource_id in asked:
        columns = _type_columns(policy, key)
        if columns:
            wanted.setdefault((key[0], columns), set()).add(resource_id)
    # Only the shared type probe deduplicates ids. The checks below stay in
    # request order, including repeated positions.
    read = {
        group: _row_types(using, group[0], group[1], sorted(ids)) for group, ids in wanted.items()
    }
    types = [
        read.get((key[0], _type_columns(policy, key)), {}).get(resource_id)
        for _operation, key, resource_id in asked
    ]
    lower = _points(asked, "lower", types)
    # The bounds differ only where a caveat or a recursion is in reach.
    open_: list[tuple[int, bool]] = []
    for position, (operation, key, _resource_id) in enumerate(asked):
        if lower[position]:
            continue
        recursive = _recursive(operation, key)
        if recursive or not operation.verdicts(key).empty:
            open_.append((position, recursive))
    upper = dict(
        zip(
            (position for position, _recursive_ in open_),
            _points(
                [asked[position] for position, _recursive_ in open_],
                "upper",
                [types[position] for position, _recursive_ in open_],
            ),
            strict=True,
        )
    )
    probed = [position for position, recursive in open_ if recursive and upper[position]]
    deep = dict(
        zip(
            probed,
            _points(
                [asked[position] for position in probed],
                "depth",
                [types[position] for position in probed],
            ),
            strict=True,
        )
    )
    return [
        _answer(
            lower[position],
            lower[position] or upper.get(position, False),
            deep.get(position, False),
            policy=policy,
            resource=item.resource,
            action=item.action,
            actor=item.subject,
            context=item.context,
            using=using,
        )
        for position, item in enumerate(items)
    ]


# ---------- Scopes ----------


def _scope_statement(
    operation: _Operation,
    model: type[models.Model],
    key: Key,
    *,
    mode: str,
    alias: str,
    reason: str,
    origin: rowscope.Origin = "other",
    slots: int | None = None,
    witness: bool | None = None,
    inherited: tuple[Key, ...] = (),
    answers: Mapping[tuple[str, str, str], bool] | None = None,
    actor_identity: ActorOperands | None = None,
    carrying_aliases: set[str] | None = None,
    allow_keep: bool = True,
    even_exclusion_facts: bool = False,
    writing: bool = False,
    generic_types: TypeChoices = (),
    candidate_types_read: bool = False,
    candidate_ref: Col | None = None,
    covered: bool = False,
    covered_targets: frozenset[Key] = frozenset(),
) -> tuple[_Kept | bool, str, tuple[tuple[str, str], ...] | None]:
    """The ids of ``model`` the actor holds ``key`` on, as SQL.

    ``False`` when there are none.  ``every`` is set when every row qualifies
    and the SQL is only the policy fence. ``slots`` bounds the rows the
    statement visits to that many candidate identities, parameters bound when
    it renders (``_candidate_slots``). ``witness`` is the answer
    of ``_constant_witness``: when ``True`` the statement is the constant
    arms alone; when ``False`` it is the policy's without them. ``covered``
    renders in the evaluator scope whose witnesses cover ``key``
    (``scope_expression``): the statement is the policy fence alone and reads
    no grant; ``covered_targets`` hold outright in positive position there, so
    an arrow to one is its link's existence test. ``inherited`` selects the
    targets' constant rechecks alone,
    retaining live membership. Revocation may deny other inherited grants
    until a fresh evaluator scope.
    ``answers`` is the scope's pinned fixed-target map, also part of this
    statement's key. A no folds only a granting lower-bound arrow; a qualifying
    yes selects its live union arm. Stale choices may lose grants, never add rows;
    only a covered read admits rows the policy leaves out (``CONS.covered-read-scope``).
    """
    if covered:
        return _covering_statement(operation, key), reason, None
    if witness:
        # The constant gate is all-row and no reach answer could change it.
        # Scope preparation pins none beside a positive own witness; a map
        # handed in regardless is ignored, which is the setting-off result.
        return _constant_statement(operation, key), reason, None
    verdicts = operation.verdicts(key)
    label = model._meta.label_lower
    fold = key if witness is False else None
    materialize = writing and not connections[operation.using].features.update_can_self_select
    # PostgreSQL can plan an inline membership as the rescanned inner side of
    # a nested loop, rebuilding the readable set for every outer row. A compiled
    # read's uncorrelated membership is therefore one MATERIALIZED id set, built
    # once per statement. Candidate probes, bounded slots and correlated subject
    # operands are row-dependent or already small and stay inline. A keys
    # lowering keeps its own inline structure and size contracts.
    postgres_read = (
        connections[operation.using].vendor == "postgresql"
        and not writing
        and not in_model_write(operation.using)
    )
    once = postgres_read and candidate_ref is None and slots is None and actor_identity is None
    identity = resource_id_attr(model)
    identity_field, _ = model_identity_fields(model, identity)
    restricted = postgres_read and identity_field.unique and candidate_ref is not None

    at = _model_at(model)
    if restricted:
        at = replace(at, restricted=True)

    def reference() -> Compiler:
        # The builder and the fallback see exactly the same choices. A size
        # refusal discards the builder's inline predicates with its compiler.
        return operation.compiler(
            verdicts,
            fold=fold,
            witnessed=frozenset(inherited),
            covered=covered_targets,
            answers=answers,
            actor_identity=actor_identity,
            even_exclusion_facts=even_exclusion_facts,
            point=PointRow(at.ref, (), generic_types) if generic_types else None,
        )

    answer_key = tuple((*question, answer) for question, answer in sorted((answers or {}).items()))
    scope_shape = (
        (origin, label, key, fold is not None, inherited, slots)
        + ((answer_key,) if answer_key else ())
        + (("even_exclusion_facts",) if even_exclusion_facts else ())
        + (("materialized",) if materialize else ())
        + (("once",) if once else ())
        + ((("covered", tuple(sorted(covered_targets))),) if covered_targets else ())
        + (("restricted",) if restricted else ())
        # A PostgreSQL read keeps a union of row ids to its slots; a write does not.
        + (("slots",) if postgres_read and slots is not None else ())
        + ((generic_types,) if generic_types else ())
        + (
            (
                (
                    "candidate_row",
                    candidate_ref.alias,
                    candidate_ref.target.model._meta.label_lower,
                    candidate_ref.target.name,
                    tuple(sorted(carrying_aliases or ())),
                ),
            )
            if candidate_ref is not None
            else ()
        )
    )

    refusal: tuple[Any, ...] | None = None
    refused: dict[str, Any] | None = {} if not reason and _counting(operation.using) else None

    def lookup(inputs: tuple[Any, ...], limits: rowscope._Size) -> tuple[str, _Kept | bool | None]:
        nonlocal refusal
        full = (*operation.unprofiled, "lowered", inputs, "scope", mode, *scope_shape)
        kept = operation._kept(full, limits)
        if kept is not None:
            return "", kept
        # These inputs can share the decision to skip expansion even when
        # the readers' full profiles require different compiled templates.
        refusal = (*full, "size", limits)
        index = operation.policy.key, refusal
        with _lock:
            entry = _statements.get(index)
            previous = entry[0] if entry is not None else None
            # Complete an unobserved refusal once when counting starts.
            if isinstance(previous, dict) and (refused is None or previous):
                _statements.move_to_end(index)
                if refused is not None:
                    refused.update(previous)
                refusal = None
                return "size", None
        return "", None

    lowered = None
    if not reason:
        reason, plan = rowscope._preflight(
            operation,
            model,
            key,
            at,
            alias=alias,
            origin=origin,
            slots=slots,
            reference=reference,
            candidate_probe=candidate_ref is not None,
            candidate_types_read=candidate_types_read,
            refused=refused,
            lookup=lookup if allow_keep and verdicts.empty else None,
        )
        if isinstance(plan, (_Kept, bool)):
            return plan, reason, plan.row_labels if isinstance(plan, _Kept) else ()
        lowered = plan

    slot_params: tuple[_Param, ...] = ()
    if slots is not None:
        _field, scalar = model_identity_fields(model, identity)
        slot_params = tuple(_Param(slot, scalar) for slot in _CANDIDATES[:slots])

    def build() -> bool | tuple[models.QuerySet[Any], bool | Literal["bound"]]:
        if lowered is None:
            compiler = reference()
            # On PostgreSQL a union of the row's ids keeps only its slots: the
            # planner pushes them into each arm instead of enumerating every
            # readable row, and possibly rescanning that union once per slot.
            predicate = compiler.holds(
                key, replace(at, slots=slot_params) if postgres_read else at, Bound.LOWER
            )
        else:
            compiler = lowered.compiler
            predicate = lowered.emit()
        if is_false(predicate) or (
            predicate is _BOUND and lowered is not None and origin == "root"
        ):
            return False
        gate = operation.gate()
        if is_true(predicate):
            return gate.values("pk"), True
        rows = model._base_manager.using(operation.using)
        if slots is not None:
            # A plain ``In``: a related identity's lookup would coerce the slots to ints.
            rows = rows.filter(In(F(identity), list(slot_params)))
        # The row predicate goes last: it holds the nested subqueries.
        if candidate_ref is not None:
            # Block semi-join pullup inside the indexed candidate probe. Target
            # memberships stay uncorrelated and may be hashed once per statement.
            predicate = Q(Coalesce(predicate, False, output_field=models.BooleanField()))
        # The policy fence belongs to the statement, not to a materialized
        # set's body: it is applied to the selection from that set instead.
        materialized_set = once and lowered is None
        fenced = Q(Exists(gate))
        selected = (
            rows.filter(predicate if materialized_set else fenced & predicate)
            .order_by()
            .values(identity)
        )
        # Key paths can refer to the same source many times. Give that
        # table one short local name, also inside the candidate probe.
        key_paths = lowered is not None and (
            lowered._columns or lowered._paths.keys() - lowered._direct.keys()
        )
        if carrying_aliases is not None or key_paths:
            local = set(selected.query.alias_map)
            names = local | (carrying_aliases or set())
            # change_aliases removes and appends each renamed FROM item. A
            # candidate predicate can add joins, so rename its entire FROM
            # sequence in Django's order to keep the base table before them.
            renamed = (
                list(selected.query.alias_map)
                if candidate_ref is not None or key_paths
                else sorted(local & (carrying_aliases or set()))
            )
            aliases: dict[str | None, str] = {
                alias: safe_name(
                    f"_k{index}" if key_paths else f"rebac_projected_resource_{index}", names
                )
                for index, alias in enumerate(renamed)
            }
            selected.query.change_aliases(aliases)
        if candidate_ref is not None:
            # Add the external column after renaming the local aliases; otherwise
            # a same-table scope would rename both sides into a tautology.
            selected = (
                selected.filter(Exact(F(identity), candidate_ref))
                .annotate(_rebac_candidate_count=Count("*"))
                .values("_rebac_candidate_count")
            )
            # Grouping by the selected unique identity preserves row existence.
            # The aggregate projection prevents PostgreSQL from replacing this
            # correlated EXISTS with an AlternativeSubPlan over the whole model.
        if materialize:
            # MySQL must not merge the resource-table read into its UPDATE or
            # DELETE target. DISTINCT keeps this id set materialized, including
            # when the assembler writes a wide CTE's body in place.
            selected = compiler._ids(selected.distinct())
        elif materialized_set:
            selected = compiler._ids(selected, materialized=True).filter(fenced)
        return compiler.statement(selected), "bound" if predicate is _BOUND else False

    # Only the lowering has its own mode. Every fallback uses the same
    # template as a compiled read, even on a remembered size refusal.
    template_mode = "" if mode == "keys" and lowered is None else mode
    statement = operation.statement(
        ("scope", template_mode, *scope_shape),
        verdicts,
        build,
        allow_keep=allow_keep,
        lowered=lowered,
    )
    if reason == "size" and refusal is not None:
        operation._remember(refusal, refused or {})
    if refused and isinstance(statement, _Kept):
        statement = replace(statement, description=refused)
    return statement, reason, lowered.arms if lowered is not None else None


def _literal_constraints(
    lhs: Any, where: Any, *, lookups: tuple[type[Lookup], ...], limit: int
) -> Iterator[tuple[Col, tuple[Any, ...]]]:
    """Literal constraints on this alias along the mandatory AND path."""
    if type(lhs) is not Col:
        return
    pending = [where]
    while pending:
        node = pending.pop()
        if type(node) is WhereNode:
            if node.connector == "AND" and not node.negated:
                pending.extend(node.children)
            continue
        if type(node) not in lookups:
            continue
        column, value = node.lhs, node.rhs
        if type(node) is TupleIn:
            if (
                type(column) is not ColPairs
                or len(column.targets) != 1
                or len(column.sources) != 1
                or type(value) not in (list, tuple)
                or len(value) != 1
            ):
                continue
            [value] = value
            if type(value) not in (list, tuple) or len(value) != 1:
                continue
            [value] = value
            [column] = column.get_cols()
        if type(column) is not Col or column.alias != lhs.alias:
            continue
        values: tuple[Any, ...]
        if type(node) in (IsNull, RelatedIsNull):
            if value is not True:
                continue
            values = ()
        elif type(node) in (In, RelatedIn):
            if type(value) not in (list, tuple) or len(value) > limit:
                continue
            values = tuple(value)
        else:
            values = (value,)
        yield column, values


def _known_identities(
    model: type[models.Model], lhs: Any, where: Any, using: str
) -> tuple[int, ...] | None:
    """Native literal identities mandatory in this resolved query, or no proof."""
    if type(lhs) is not Col:
        return None
    identity = resource_id_attr(model)
    if lhs.target is model._meta.pk:
        field = integer_primary_key(model, identity)
        if field is None:
            return None
        scalar = field.get_col(lhs.alias).output_field
    else:
        # A separate unique identity can also bound the compiled read.
        # Its column may be a single ordinary key to the integer scalar.
        field, scalar = model_identity_fields(model, identity)
        if type(scalar) not in _NATIVE_INTEGER_FIELDS:
            return None
        if field is not scalar and (
            type(field) not in (models.ForeignKey, models.OneToOneField)
            or cast(models.ForeignKey[Any, Any], field).target_field is not scalar
        ):
            return None
    if not field.unique or lhs.target is not field or lhs.output_field is not scalar:
        return None
    codec = identity_codec(model, identity)
    for column, values in _literal_constraints(
        lhs,
        where,
        lookups=(Exact, IntegerFieldExact, RelatedExact, In, TupleIn),
        limit=_CANDIDATE_LIMIT,
    ):
        if column.target is not field or (
            column.output_field is not field and column.output_field is not scalar
        ):
            continue
        if (
            not values
            or any(type(item) is not int for item in values)
            or len(set(values)) != len(values)
        ):
            continue
        try:
            for item in values:
                codec.wire(item, using=using)
        except SchemaError:
            continue
        return values
    return None


def _known_types(
    model: type[models.Model], lhs: Any, where: Any, using: str, columns: tuple[str, ...]
) -> TypeChoices:
    """Query-only type proof, using already cached metadata and no new read."""
    if not columns or type(lhs) is not Col:
        return ()
    identity, _ = model_identity_fields(model, resource_id_attr(model))
    if lhs.target is not identity:
        return ()
    from django.contrib.contenttypes.models import ContentType

    cached = cast(Any, ContentType.objects)._cache.get(using, {})
    fields = {model._meta.get_field(name): name for name in columns}
    choices: dict[str, set[tuple[str, str]]] = {}
    for column, values in _literal_constraints(
        lhs,
        where,
        lookups=(Exact, IntegerFieldExact, RelatedExact, In, RelatedIn, IsNull, RelatedIsNull),
        limit=_TYPE_LITERAL_LIMIT,
    ):
        if column.target not in fields:
            continue
        if any(type(item) is not int or item not in cached for item in values):
            continue
        targets = {(cached[item].app_label, cached[item].model) for item in values}
        name = fields[column.target]
        choices[name] = choices[name] & targets if name in choices else targets
    return tuple((name, tuple(sorted(targets))) for name, targets in sorted(choices.items()))


def _verdict_key(verdicts: CaveatVerdicts) -> tuple[Any, ...]:
    return verdicts.true_keys, verdicts.false_keys, frozenset(verdicts.unknown.items())


class _Scope(Expression):
    """A queryset scope with policy, caveat verdicts and constant-arm witness pinned when built.

    ``witness`` is the own constant-arm answer when built. ``inherited`` names
    positive target witnesses. Only their constant arms are rechecked, unless
    ``covering`` names the evaluator now rendering, whose witnesses cover the read.
    ``answers`` pins only known fixed-target answers, including those not used
    by lowering. The identical map partitions the kept statement and compiler.
    """

    def __init__(
        self,
        backend: LocalBackend,
        model: type[models.Model],
        action: str,
        actor: SubjectRef,
        using: str,
        policy: _Policy,
        verdicts: CaveatVerdicts,
        witness: bool | None = None,
        inherited: tuple[Key, ...] = (),
        answers: Mapping[tuple[str, str, str], bool | None] | None = None,
        even_exclusion_facts: bool = False,
        *,
        origin: rowscope.Origin = "other",
    ) -> None:
        super().__init__(output_field=models.BooleanField())
        self.backend = backend
        self.model = model
        self.action = action
        self.actor = actor
        self.using = using
        self.policy = policy
        self.verdicts = verdicts
        self.witness = witness
        self.inherited = inherited
        self.even_exclusion_facts = even_exclusion_facts
        self.origin: rowscope.Origin = origin
        self.answers = MappingProxyType(
            {
                question: answer
                for question, answer in sorted((answers or {}).items())
                if answer is not None
            }
        )
        self.operation: _Operation | None = None
        # The evaluator scope whose witnesses cover this read, or its
        # ``covered_targets`` (``scope_expression``).
        self.covering: weakref.ref[Any] | None = None
        self.covers_all = False
        self.covered_targets: frozenset[Key] = frozenset()
        self.lhs: Any = F(resource_id_attr(model))
        self.generic_types: TypeChoices = ()
        self.candidate_types_read = False
        self.candidates: tuple[Any, ...] | None = None

    @cached_property
    def identity(self) -> tuple[Any, ...]:
        # Django hashes predicates during expression replacement. Use the
        # statement's revision and deadline interval, never the loaded schema
        # or its mutable caches. A manual revision is bound by its own backend.
        # Read the operands on this clone: resolution and relabeling replace them.
        return (
            type(self),
            self.backend,
            self.policy.key[1],
            self.policy.fence,
            self.model,
            self.action,
            self.actor,
            self.using,
            self.lhs,
            self.origin,
            _verdict_key(self.verdicts),
            self.witness,
            self.inherited,
            tuple(self.answers.items()),
            self.even_exclusion_facts,
            self.covering,
            self.covers_all,
            self.covered_targets,
            self.operation.shape if self.operation is not None else None,
            self.generic_types,
            self.candidate_types_read,
            self.candidates,
        )

    def get_source_expressions(self) -> list[Any]:
        return [self.lhs]

    def set_source_expressions(self, exprs: Any) -> None:
        [self.lhs] = exprs
        self.__dict__.pop("identity", None)

    def as_sql(self, compiler: Any, connection: Any) -> tuple[str, tuple[Any, ...]]:
        resource_type = model_resource_type(self.model)
        if resource_type is None:
            return "(1 = 0)", ()
        key = (resource_type, self.action)
        operation = self.operation or _Operation.begin(
            self.backend, self.actor, self.using, policy=self.policy
        )
        operation.adopt(key, self.verdicts)
        # A query that names the identities it reads proves access over
        # exactly those rows; every other shape uses the general scope.
        identities = (
            self.candidates
            if self.candidates is not None
            else _known_identities(self.model, self.lhs, compiler.query.where, self.using)
            if self.operation is None
            else None
        )
        writing = isinstance(compiler, (SQLUpdateCompiler, SQLDeleteCompiler))
        mode, origin, reason = rowscope.eligibility(
            self.origin,
            writing=writing or in_model_write(connection.alias),
            # A plain queryset can reuse a previously executed root as a
            # set operand. Django passes the outer connection to its compiler
            # (ctes.root_call) without marking that Query as a subquery.
            subquery=compiler.query.subquery or getattr(compiler, "_rebac_scope_embedded", False),
        )
        generic_types = (
            self.generic_types
            or _known_types(
                self.model,
                self.lhs,
                compiler.query.where,
                self.using,
                _type_columns(self.policy, key),
            )
            if self.operation is None and not writing and not in_model_write(self.using)
            else ()
        )
        candidate_ref = None
        identity_field, _ = model_identity_fields(self.model, resource_id_attr(self.model))
        if (
            connection.vendor == "postgresql"
            and self.operation is None
            and not writing
            and not in_model_write(self.using)
            and type(self.lhs) is Col
            and self.lhs.target is identity_field
            and identity_field.unique
            and not identity_field.null
            and self.lhs.alias in compiler.query.alias_map
            and compiler.query.alias_map[self.lhs.alias].join_type != LOUTER
        ):
            # A restriction is only a reason to prefer an indexed candidate
            # probe, never an authorization fact. Do not copy consumer filters
            # or correlated values into a kept permission statement.
            pending = [compiler.query.where]
            while pending:
                node = pending.pop()
                if type(node) is WhereNode:
                    if node.connector == "AND" and not node.negated:
                        pending.extend(node.children)
                elif (
                    type(node) in (Exact, IntegerFieldExact, RelatedExact, In, RelatedIn)
                    and type(node.lhs) is Col
                    and node.lhs.alias == self.lhs.alias
                ):
                    rhs = node.rhs
                    field = node.lhs.target
                    unique = field.unique and not field.null
                    if (
                        type(node) in (Exact, IntegerFieldExact, RelatedExact)
                        and (
                            (unique and type(rhs) in (int, str))
                            or (type(rhs) is Col and rhs.alias in compiler.query.external_aliases)
                        )
                    ) or (
                        type(node) in (In, RelatedIn)
                        and (type(rhs) is list or type(rhs) is tuple)
                        and all(type(value) in (int, str) for value in rhs)
                        and (
                            (unique and len(rhs) <= _ROW_PROBE_LIMIT)
                            or (
                                type(node) is RelatedIn
                                and not unique
                                and isinstance(field, models.ForeignKey)
                                and model_resource_type(field.related_model) is not None
                                and len(rhs) <= _PARENT_PROBE_LIMIT
                            )
                        )
                    ):
                        candidate_ref = self.lhs
                        break
        carrying_aliases = (
            set(compiler.query.alias_map) | set(compiler.query.external_aliases)
            if candidate_ref is not None
            else None
        )
        slots = None if identities is None else _candidate_slots(len(identities))
        decider = None if self.covering is None else self.covering()
        deciding = decider is not None and decider is current_evaluator()
        covered = deciding and self.covers_all
        covered_targets = self.covered_targets if deciding else frozenset()
        compiled, reason, lowered = _scope_statement(
            operation,
            self.model,
            key,
            mode=mode,
            alias=connection.alias,
            reason=reason,
            origin=origin,
            slots=slots,
            witness=self.witness,
            inherited=self.inherited,
            answers=self.answers,
            even_exclusion_facts=self.even_exclusion_facts,
            allow_keep=self.operation is None,
            writing=writing,
            generic_types=generic_types,
            candidate_types_read=self.candidate_types_read,
            candidate_ref=candidate_ref,
            carrying_aliases=carrying_aliases,
            covered=covered,
            covered_targets=covered_targets,
        )
        params: tuple[Any, ...]
        if (
            mode == "keys"
            and origin == "root"
            and (isinstance(compiled, bool) or compiled.bound_only)
        ):
            if counts := _counting(connection.alias):
                counts._no_scope[*key, origin, "empty"] += 1
            raise EmptyResultSet
        if isinstance(compiled, bool):
            # ``True`` cannot occur: a statement that admits rows is a gate.
            fragment, params = "(1 = 0)", ()
        else:
            sql, params = compiled.render(
                operation.bound(compiled.params, candidates=identities or ())
            )
            if compiled.every or candidate_ref is not None:
                fragment = f"EXISTS {sql}"
            else:
                lhs_sql, lhs_params = compiler.compile(self.lhs)
                fragment = f"({lhs_sql} IN {sql})"
                params = (*lhs_params, *params)
                if (
                    connection.vendor == "postgresql"
                    and compiler.query.subquery
                    and compiler.query.get_external_cols()
                    and isinstance(self.lhs, Col)
                    and not self.lhs.target.null
                    and self.lhs.alias in compiler.query.alias_map
                    and compiler.query.alias_map[self.lhs.alias].join_type != LOUTER
                ):
                    # A correlated subquery keeps its uncorrelated set hashable instead
                    # of a semi-join rescanned per outer row. Never wrap other scope
                    # membership: above hash memory the wrapped set becomes a plain
                    # SubPlan that rescans it per row, where a semi-join reads it once.
                    # Only a non-NULL operand can keep its answer under COALESCE.
                    fragment = f"COALESCE({fragment}, FALSE)"
        if counts := _counting(connection.alias):
            outcome = (
                "covered"
                if covered
                else "witness"
                if self.witness
                else "lowered:unanchored"
                if isinstance(compiled, _Kept) and compiled.unanchored
                else "lowered"
                if lowered is not None
                else f"compiled:{reason}"
            )
            counts._render(
                fragment,
                (*key, origin, outcome),
                lowered or (),
                policy=self.policy,
                size=compiled.figures() if isinstance(compiled, _Kept) else None,
            )
        return fragment, params


@schema_operation
def scope_q(
    *,
    backend: LocalBackend,
    model: type[models.Model],
    action: str,
    actor: SubjectRef,
    using: str,
    origin: rowscope.Origin = "other",
) -> Q:
    if model_resource_type(model) is None:
        return Q(pk__in=[])
    return Q(
        scope_expression(
            backend=backend, model=model, action=action, actor=actor, using=using, origin=origin
        )
    )


@schema_operation
def scope_expression(
    *,
    backend: LocalBackend,
    model: type[models.Model],
    action: str,
    actor: SubjectRef,
    using: str,
    identity: Expression | None = None,
    origin: rowscope.Origin = "other",
    exact: bool = False,
) -> Expression:
    """The Boolean scope of ``model`` rows, with its policy, caveat verdicts,
    own/inherited witnesses and fixed-target reach answers pinned now.

    Rendering reuses these choices without another probe. Unknown answers
    are omitted; the remaining map keys and selects the scope statement.
    ``identity`` replaces the scope's own identity column, for a caller that
    resolved it through another query path. A read of the model's read action
    outside a model write that the actor's witnesses cover admits every row
    in this evaluator scope (``CONS.covered-read-scope``); ``exact`` keeps the
    policy, for a point check.
    """
    resource_type = model_resource_type(model)
    if resource_type is None:
        return Value(False, output_field=models.BooleanField())
    key = (resource_type, action)
    policy = _policy(backend)
    reach = current_evaluator() is not None and app_settings.REBAC_CONSTANT_ARM_REACH
    # Plan the original reach independently of the reader. A refusal still
    # needs the compiler's fixed-target answers, including on a size miss.
    _, _, reason = rowscope.eligibility(origin, writing=in_model_write(using))
    if not reason:
        policy.row_plan(key)
    operation = _Operation.begin(backend, actor, using, policy=policy)
    even_exclusion_facts = app_settings.REBAC_EVEN_EXCLUSION_FACTS
    evaluator = current_evaluator()
    program = policy.program
    # A read the actor's witnesses may cover (CONS.covered-read-scope).
    reads = (
        evaluator is not None
        and operation.context is None
        and not exact
        and action == model_read_action(model)
        and not in_model_write(using)
    )
    targets: tuple[Key, ...] = ()
    positive: tuple[Key, ...] = ()
    if evaluator is not None and operation.context is None:
        # Discovery uses the ordinary, unprofiled constant-arm proof. Only
        # share it when the schema itself rules out caveats.
        caveated = policy.caveated.get(key)
        if caveated is None:
            caveated = policy.caveated[key] = caveated_relations(policy.schema, key)
        memo = (operation.shape if caveated else operation.unprofiled, key)
        for wide in (False, True) if reads else (False,):
            cached = operation.policy.inherited.get((*memo, wide))
            if cached is None:
                compiler = operation.compiler(operation.verdicts(key))
                cached = operation.policy.inherited[(*memo, wide)] = tuple(
                    target
                    for target in program.inherited_targets(key, positive=wide)
                    if compiler.constant_arms(target)
                )
            if wide:
                positive = tuple(target for target in cached if target not in targets)
            else:
                targets = cached
    (witness, *decisions), answers = _constant_witnesses(
        operation,
        (key, *targets, *positive),
        inherited=True,
        installed=len(targets),
        even_exclusion_facts=even_exclusion_facts,
        reach=key if reach else None,
    )
    inherited = tuple(
        target
        for target, decision in zip(targets, decisions[: len(targets)], strict=True)
        if decision is True
    )
    witnessed = frozenset(
        target
        for target, decision in zip((*targets, *positive), decisions, strict=True)
        if decision is True
    )
    whole = reads and (witness is True or program.covered(key, witnessed))
    covered_targets = (
        frozenset(
            target
            for target in program.inherited_targets(key, positive=True)
            if target in witnessed or program.covered(target, witnessed)
        )
        if reads and not whole
        else frozenset()
    )
    covering = (
        weakref.ref(evaluator) if evaluator is not None and (whole or covered_targets) else None
    )
    if covering is not None:
        # A weak reference can only be hashed for the first time while live.
        hash(covering)
    expression = _Scope(
        backend,
        model,
        action,
        actor,
        using,
        operation.policy,
        operation.verdicts(key),
        witness,
        inherited,
        answers,
        even_exclusion_facts=even_exclusion_facts,
        origin=origin,
    )
    # Inside this evaluator scope a covered read reads every row, and a
    # covered target's arrow is its link's existence test.
    expression.covering = covering
    expression.covers_all = whole
    expression.covered_targets = covered_targets
    if identity is not None:
        expression.set_source_expressions([identity])
    return expression


class _CorrelatedScope(Expression):
    """One native lower-bound scope with a row-dependent subject operand."""

    def __init__(
        self,
        operation: _Operation,
        model: type[models.Model],
        key: Key,
        resource: Expression,
        identity: Expression,
    ) -> None:
        super().__init__(output_field=models.BooleanField())
        self.operation = operation
        self.model = model
        self.key = key
        self.verdicts = operation.verdicts(key)
        self.resource = resource
        self.subject_operand = identity

    @cached_property
    def identity(self) -> tuple[Any, ...]:
        return (
            type(self),
            self.operation.backend,
            self.operation.shape,
            _verdict_key(self.verdicts),
            self.model,
            self.key,
            self.resource,
            self.subject_operand,
        )

    def get_source_expressions(self) -> list[Expression]:
        return [self.resource, self.subject_operand]

    def set_source_expressions(self, exprs: Any) -> None:
        self.resource, self.subject_operand = exprs
        self.__dict__.pop("identity", None)

    def as_sql(self, compiler: Any, connection: Any) -> tuple[str, tuple[Any, ...]]:
        subject = model_for_subject_type(self.operation.actor.subject_type)
        assert subject is not None
        _, field = model_identity_fields(*subject)
        actual = self.subject_operand.output_field
        if type(actual) is not type(field) and not (
            type(actual) in _NATIVE_INTEGER_FIELDS and type(field) in _NATIVE_INTEGER_FIELDS
        ):
            raise TypeError(
                "SubjectIdentity expression must have the subject's native identity type"
            )

        # Bind the outer operand once before entering any of the compiler's
        # nested predicates. Relabel the seed's own table before placing the
        # external expression on it, so it cannot shadow a carrying alias.
        seed = SchemaGeneration.objects.using(self.operation.using).filter(pk=1).order_by()
        seed.query.bump_prefix(compiler.query)
        binding_rows = seed.annotate(
            rebac_subject=self.subject_operand,
            rebac_subject_wire=identity_codec(*subject).to_wire(self.subject_operand),
        ).values("rebac_subject", "rebac_subject_wire")
        occupied = (
            table_names() | set(compiler.query.alias_map) | set(compiler.query.external_aliases)
        )
        name = safe_name("rebac_subject_operand", occupied)
        binding = CTE(binding_rows, name=name)
        operand = ActorOperands(
            native=Subquery(binding.queryset().values("rebac_subject")[:1], output_field=field),
            wire=Subquery(
                binding.queryset().values("rebac_subject_wire")[:1], output_field=models.TextField()
            ),
        )

        mode, origin, reason = rowscope.eligibility("other")
        compiled, reason, _ = _scope_statement(
            self.operation,
            self.model,
            self.key,
            mode=mode,
            alias=connection.alias,
            reason=reason,
            origin=origin,
            actor_identity=operand,
            carrying_aliases=occupied,
            allow_keep=False,
            writing=isinstance(compiler, (SQLUpdateCompiler, SQLDeleteCompiler)),
        )
        if isinstance(compiled, bool):
            if counts := _counting(connection.alias):
                counts._render(
                    "(1 = 0)",
                    (*self.key, origin, f"compiled:{reason}"),
                    policy=self.operation.policy,
                )
            return "(1 = 0)", ()
        values = self.operation.bound(compiled.params)
        definitions, body = compiled._bind(tuple(values))
        seed_sql, seed_params = binding_rows.query.get_compiler(connection=connection).as_sql()
        # As an application definition, the local binding retains its name
        # even when SQLite writes the dependent id sets in place.
        local = ctes.Definition(name, seed_sql, tuple(seed_params), b"")
        sql, params = compiled._alone((local, *definitions), body, second=ctes.embedded())
        if compiled.every:
            fragment = f"EXISTS {sql}"
        else:
            lhs, lhs_params = compiler.compile(self.resource)
            fragment = f"({lhs} IN {sql})"
            params = (*lhs_params, *params)
        if counts := _counting(connection.alias):
            counts._render(
                fragment,
                (*self.key, origin, f"compiled:{reason}"),
                policy=self.operation.policy,
                size=compiled.figures(),
            )
        return fragment, params


@schema_operation
def correlated_scope_expression(
    *,
    backend: LocalBackend,
    model: type[models.Model],
    action: str,
    using: str,
    subject_type: str,
    resource: Expression,
    identity: Expression,
) -> Expression:
    """Project the native lower bound on the operation's registered row subject."""
    resource_type = model_resource_type(model)
    subject = model_for_subject_type(subject_type)
    assert resource_type is not None and subject is not None
    key = (resource_type, action)
    policy = _policy(backend)
    generic = _Operation.begin(
        backend, SubjectRef.of(subject_type, ""), using, policy=policy, use_profile=False
    )
    codec = identity_codec(*subject)
    wire = codec.to_wire(identity)
    verdicts = generic.verdicts(key)
    named = []
    for wire_id in sorted(policy.program.named_ids(subject_type, root=key)):
        if not codec.is_canonical(wire_id, using=using):
            continue
        actor = SubjectRef.of(subject_type, wire_id)
        operation = _Operation.begin(backend, actor, using, policy=policy, use_profile=False)
        operation.adopt(key, verdicts)
        scope = _Scope(backend, model, action, actor, using, policy, verdicts, origin="other")
        scope.lhs = resource
        scope.operation = operation
        named.append(When(Exact(wire, Value(wire_id)), then=scope))
    return Case(
        When(Q(IsNull(wire, True)) | Q(IsNull(resource, True)), then=Value(False)),
        *named,
        default=_CorrelatedScope(generic, model, key, resource, identity),
        output_field=models.BooleanField(),
    )


# ---------- Enumeration ----------


def _named_parts(
    resource_type: str, *, schema: Schema, using: str
) -> Iterable[tuple[models.QuerySet[Any], str]]:
    """Identities of the type that no model row carries, as wire-id querysets.

    They are the ids that tuples name at either end, the fixed targets of
    constants, and the containers of attribute backings.  A foreign key can
    only name an existing row, so a field backing adds ids only when its
    target model keeps no rows.
    """
    rows = cast(Any, active_relationship_model().objects.using(using)).wire_projection()
    for type_column, id_column in (
        ("resource_type", "resource_id"),
        ("subject_type", "subject_id"),
    ):
        yield (
            rows.filter(**{type_column: resource_type}).exclude(**{f"{id_column}__in": ("", "*")}),
            id_column,
        )
    one_row = SchemaGeneration.objects.using(using).filter(pk=1)
    for definition in schema.definitions:
        for relation in definition.relations:
            targets_type = any(
                allowed.type == resource_type for allowed in relation.allowed_subjects
            )
            if targets_type and isinstance(relation.backing, ConstBinding):
                fixed = Value(relation.backing.target_id, output_field=models.CharField())
                yield one_row.annotate(_rebac_wire_id=fixed), "_rebac_wire_id"
            if targets_type and isinstance(relation.backing, FieldBinding):
                for resolved_field in resolve_field_backing(definition, relation):
                    if resolved_field.allowed.type != resource_type or stores_rows(
                        resolved_field.target_model
                    ):
                        continue
                    codec = identity_codec(
                        resolved_field.target_model, resolved_field.target_id_attr
                    )
                    yield (
                        resolved_field.queryset(using=using)
                        .order_by()
                        .annotate(_rebac_wire_id=codec.to_wire(resolved_field.target_values_path()))
                        .exclude(_rebac_wire_id__isnull=True),
                        "_rebac_wire_id",
                    )
            if definition.resource_type != resource_type or not isinstance(
                relation.backing, AttributeBinding
            ):
                continue
            attribute = resolve_attribute_backing(definition, relation)
            if attribute is None:
                continue
            if attribute.resource is not None:
                container = Value(attribute.resource, output_field=models.CharField())
                yield one_row.annotate(_rebac_wire_id=container), "_rebac_wire_id"
            else:
                yield (
                    attribute.target_model._base_manager.using(using)
                    .filter(**attribute.filters)
                    .annotate(
                        _rebac_wire_id=identity_codec(
                            attribute.target_model, attribute.field.name
                        ).to_wire(attribute.field.name)
                    )
                    .exclude(_rebac_wire_id__isnull=True),
                    "_rebac_wire_id",
                )


@dataclass(frozen=True)
class _AccessibleResources:
    """A lazy enumeration request, prepared afresh at each consumption.

    ``fresh`` is set for a call with an explicit consistency requirement
    (``_constant_witness``).
    """

    backend: LocalBackend
    resource_type: str
    action: str
    actor: SubjectRef
    using: str
    context: Mapping[str, Any] | None
    revision: str | None
    fresh: bool = False

    @schema_operation
    def _branches(self) -> list[tuple[models.QuerySet[Any], Callable[[Any], str | None]]]:
        policy = _policy(self.backend)
        if policy.snapshot.revision != self.revision:
            return []
        operation = _Operation.begin(
            self.backend, self.actor, self.using, self.context, policy, fresh=self.fresh
        )
        return _accessible_branches(self, operation)

    def __iter__(self) -> Iterator[str]:
        seen: set[str] = set()
        for rows, wire in self._branches():
            for value in rows.iterator(chunk_size=1000):
                converted = wire(value)
                if converted is not None and converted not in seen:
                    seen.add(converted)
                    yield converted

    def exists(self) -> bool:
        return any(rows.exists() for rows, _wire in self._branches())


def _accessible_branches(
    self: _AccessibleResources, operation: _Operation
) -> list[tuple[models.QuerySet[Any], Callable[[Any], str | None]]]:
    """One queryset per part of the type's universe, with its id conversion."""
    policy = operation.policy
    key = self.resource_type, self.action
    verdicts = operation.verdicts(key)
    compiler = operation.compiler(verdicts, parametric=False)
    gate = Q(Exists(operation.gate(parametric=False)))
    branches: list[tuple[models.QuerySet[Any], Callable[[Any], str | None]]] = []

    model = model_for_resource_type(self.resource_type)
    if model is not None and stores_rows(model):
        identity = resource_id_attr(model)
        codec = identity_codec(model, identity)

        def wire(value: Any) -> str | None:
            try:
                return codec.wire(value, using=self.using)
            except SchemaError:
                return None

        if self.context is None:
            even_exclusion_facts = app_settings.REBAC_EVEN_EXCLUSION_FACTS
            (witness,), answers = _constant_witnesses(
                operation,
                (key,),
                fresh=self.fresh,
                even_exclusion_facts=even_exclusion_facts,
                reach=key
                if current_evaluator() is not None and app_settings.REBAC_CONSTANT_ARM_REACH
                else None,
            )
            condition = Q(
                _Scope(
                    self.backend,
                    model,
                    self.action,
                    self.actor,
                    self.using,
                    policy,
                    verdicts,
                    witness,
                    answers=answers,
                    even_exclusion_facts=even_exclusion_facts,
                    origin="other",
                )
            )
        else:
            condition = gate & compiler.holds(key, _model_at(model), Bound.LOWER)
        rows = model._base_manager.using(self.using).filter(condition)
        branches.append(
            (compiler.statement(rows.order_by().values_list(identity, flat=True)), wire)
        )
    elif model is None:
        # A configured User or Group mapping has rows but no resource model.
        subject = model_for_subject_type(self.resource_type)
        if subject is not None and stores_rows(subject[0]):
            subject_codec = identity_codec(subject[0], subject[1])
            subject_rows = (
                subject[0]
                ._base_manager.using(self.using)
                .order_by()
                .annotate(_rebac_wire_id=subject_codec.to_wire(subject[1]))
                .exclude(_rebac_wire_id__isnull=True)
            )
            at = At(self.resource_type, F("_rebac_wire_id"), None, False)
            branches.append(
                (
                    compiler.statement(
                        subject_rows.filter(gate & compiler.holds(key, at, Bound.LOWER))
                        .order_by()
                        .values_list("_rebac_wire_id", flat=True)
                    ),
                    lambda value: value or None,
                )
            )
    for named, column in _named_parts(self.resource_type, schema=policy.schema, using=self.using):
        at = At(self.resource_type, F(column), None, False)
        branches.append(
            (
                compiler.statement(
                    named.filter(gate & compiler.holds(key, at, Bound.LOWER))
                    .order_by()
                    .values_list(column, flat=True)
                    .distinct()
                ),
                lambda value: value or None,
            )
        )
    return branches


@schema_operation
def accessible_ids(
    *,
    backend: LocalBackend,
    resource_type: str,
    action: str,
    actor: SubjectRef,
    using: str,
    context: Mapping[str, Any] | None = None,
    fresh: bool = False,
) -> _AccessibleResources:
    _schema_now, snapshot = _schema(backend)
    return _AccessibleResources(
        backend, resource_type, action, actor, using, context, snapshot.revision, fresh
    )


@schema_operation
def grants_all(
    *,
    backend: LocalBackend,
    resource_type: str,
    action: str,
    actor: SubjectRef,
    using: str,
    context: Mapping[str, Any] | None = None,
) -> bool:
    """Whether the action holds on every row of the type.

    It holds at the empty id, which no row-specific fact names.  That proves
    it for every row only while such facts can only add to it: an exclusion
    on the row itself can take it away from one row, so it never holds for all.
    """
    schema, _snapshot = _schema(backend)
    if _excludes_on_the_row(schema, resource_type, action):
        return False
    return _point_result(
        backend=backend,
        resource=ObjectRef(resource_type, ""),
        action=action,
        actor=actor,
        context=context,
        using=using,
        lower_only=True,
    )[0]


def _excludes_on_the_row(schema: Schema, resource_type: str, action: str) -> bool:
    """Whether the permission, or one it names on the same type, has an exclusion.

    An arrow is evaluated on another object; an exclusion there takes nothing
    from this row that the arrow's own row-specific relation does not decide.
    """
    definition = schema.get_definition(resource_type)
    if definition is None:
        return False
    seen: set[str] = set()

    def visit(name: str) -> bool:
        if name in seen:
            return False
        seen.add(name)
        permission = find_permission(definition, name)
        return permission is not None and excludes(permission.expression)

    def excludes(expression: PermExpr) -> bool:
        if isinstance(expression, PermBinOp):
            return expression.op == "-" or excludes(expression.left) or excludes(expression.right)
        if isinstance(expression, PermRef):
            return visit(expression.name)
        return False

    return visit(action)


@schema_operation
def held(
    *,
    backend: LocalBackend,
    resource_type: str,
    action: str,
    actor: SubjectRef,
    ids: Iterable[str],
    using: str,
    origin: rowscope.Origin = "other",
    context: Mapping[str, Any] | None = None,
) -> set[str]:
    """The ids among ``ids`` on which the actor holds the action.

    Stored-row candidates share one scoped statement per chunk. Canonical ids
    absent from stored rows and ids of a type without rows share a bulk point
    check. A depth-uncertain id counts as not held instead of raising as
    ``check_access`` does.
    """
    return _held(
        backend=backend,
        origin=origin,
        resource_type=resource_type,
        action=action,
        actor=actor,
        ids=ids,
        using=using,
        context=context,
    )


@schema_operation
def held_many(
    *,
    backend: LocalBackend,
    resource_type: str,
    actions: Iterable[str],
    actor: SubjectRef,
    ids: Iterable[str],
    using: str,
    origin: rowscope.Origin = "other",
    context: Mapping[str, Any] | None = None,
) -> dict[str, set[str]]:
    """The ids among ``ids`` the actor holds, per action, deciding equal permissions once.

    A field gate is often an alias of a shared permission: actions whose
    expressions are equal share one decision. Only an unmodified policy shares;
    an override carries action-specific sites and deadlines.
    """
    if isinstance(actions, str):
        raise TypeError("actions must be an iterable of names, not a bare string")
    names = tuple(dict.fromkeys(actions))
    candidates = tuple(dict.fromkeys(ids))
    if not names:
        return {}
    if not candidates:
        return {name: set() for name in names}
    policy = _policy(backend)
    shared = not policy.tagged.arms and not policy.tagged.sites
    decisions: dict[object, set[str]] = {}
    answers: dict[str, set[str]] = {}
    for name in names:
        permission = policy.tagged.schema.get_permission(resource_type, name)
        key: object = (
            ("expression", permission.expression)
            if permission is not None and shared
            else ("action", name)
        )
        if key not in decisions:
            decisions[key] = set(
                _held(
                    backend=backend,
                    origin=origin,
                    resource_type=resource_type,
                    action=name,
                    actor=actor,
                    ids=candidates,
                    using=using,
                    context=context,
                )
            )
        answers[name] = set(decisions[key])
    return answers


def _row_verdicts(
    model: type[models.Model],
    identity: str,
    native: Mapping[Any, str],
    scope: Q | Expression,
    using: str,
    *,
    generic_types: TypeChoices = (),
) -> Iterator[tuple[Any, bool]]:
    """One scope per chunk; a pruned scope uses the existing candidate slots."""
    rows = model._base_manager.using(using).order_by()
    values = list(native)
    size = _CANDIDATE_LIMIT if generic_types else 500
    for start in range(0, len(values), size):
        chunk = values[start : start + size]
        yield from _row_verdict_query(rows, identity, chunk, scope, generic_types)


def _row_verdict_query(
    rows: models.QuerySet[Any],
    identity: str,
    chunk: list[Any],
    scope: Q | Expression,
    generic_types: TypeChoices,
) -> models.QuerySet[Any, tuple[Any, bool]]:
    """The bounded projection, also used to measure specific candidate widths."""
    expression = scope
    if generic_types:
        assert isinstance(scope, _Scope)
        expression = scope.copy()
        expression.generic_types = generic_types
        expression.candidates = tuple(chunk)
    verdict = models.Case(
        models.When(expression, then=models.Value(True)),
        default=models.Value(False),
        output_field=models.BooleanField(),
    )
    return rows.filter(**{f"{identity}__in": chunk}).values_list(identity, verdict)


def _held(
    *,
    backend: LocalBackend,
    resource_type: str,
    action: str,
    actor: SubjectRef,
    ids: Iterable[str],
    using: str,
    context: Mapping[str, Any] | None,
    origin: rowscope.Origin = "other",
) -> set[str]:
    pending = set(ids)
    pending.discard("")
    if not pending:
        return set()
    found: set[str] = set()
    model = model_for_resource_type(resource_type)
    if model is not None and stores_rows(model):
        identity = resource_id_attr(model)
        codec = identity_codec(model, identity)
        _, identity_field = model_identity_fields(model, identity)
        # Wire order determines both the probe batches and the padded
        # candidate slots. Neither should inherit the set's iteration order.
        native = {
            identity_field.to_python(value): value
            for value in sorted(pending)
            if codec.is_canonical(value, using=using)
        }
        if not native:
            return set()
        pending = set(native.values())
        if context is None:
            key = resource_type, action
            policy = _policy(backend)
            columns = _type_columns(policy, key)
            types = _row_types(using, resource_type, columns, native.values(), named=True)
            generic_types = (
                _present_types(_declared_types(policy, key), types.values()) if types else ()
            )
            # A row deleted after preparation must not retry as a tuple-only id.
            pending.difference_update(types)
            scope = scope_expression(
                backend=backend,
                model=model,
                action=action,
                actor=actor,
                using=using,
                origin=origin,
            )
            if columns and isinstance(scope, _Scope):
                # _present_types deliberately omits a column when the
                # candidates include every declared type. That is still
                # an exact choice at this reference, even with an empty map.
                scope.candidate_types_read = True
            for identity_value, allowed in _row_verdicts(
                model, identity, native, scope, using, generic_types=generic_types
            ):
                value = native[identity_value]
                pending.discard(value)
                if allowed:
                    found.add(value)
    if not pending:
        return found
    # Ids that name no row, and every id under a caveat context, are checked
    # in bulk, as check_access answers them.
    candidates = sorted(pending)
    items = [
        CheckItem(actor, action, ObjectRef(resource_type, value), context) for value in candidates
    ]
    try:
        answers = check_many(backend=backend, items=items, using=using)
    except PermissionDepthExceeded:
        # A bulk check raises for its first deep item with no other answer:
        # each item is checked alone, and a deep one is not held.
        for item in items:
            try:
                answer = check_many(backend=backend, items=[item], using=using)[0]
            except PermissionDepthExceeded:
                continue
            if answer.allowed:
                found.add(item.resource.resource_id)
        return found
    found.update(value for value, answer in zip(candidates, answers, strict=True) if answer.allowed)
    return found


@schema_operation
def lookup_subjects(
    *,
    backend: LocalBackend,
    resource: ObjectRef,
    action: str,
    subject_type: str,
    using: str,
    context: Mapping[str, Any] | None = None,
) -> list[SubjectRef | WildcardSubject]:
    """Definite subjects, retaining wildcard classes and their finite exclusions.

    All source arms supply identity distinctions, including subtraction's
    right operand. An ordinary unnamed subject tests the class remainder;
    checking the literal wildcard as an actor would lose its exclusions.
    The compiled lower bound is the only authority for either decision.
    """
    policy = _policy(backend)
    program = _subjects_program(policy)
    candidates = named_subjects(
        schema=policy.snapshot.schema,
        resource=resource,
        action=action,
        subject_type=subject_type,
        using=using,
        program=program,
    )
    if not candidates:
        return []
    types = _key_types(policy, using, (resource.resource_type, action), (resource.resource_id,))

    has_wildcard = any(isinstance(candidate, WildcardSubject) for candidate in candidates)

    def holds(candidate: SubjectRef) -> bool:
        safe = _point_result(
            backend=backend,
            resource=resource,
            action=action,
            actor=candidate,
            context=context,
            using=using,
            lower_only=True,
            types=types,
        )[0]
        if not safe or not candidate.optional_relation or not has_wildcard:
            return safe
        # SpiceDB's subject lookup does not expand a wildcard into qualified
        # identities, even in an intersection. Intersect its compiled lower
        # bound with the safe Check answer (which covers wildcard exclusions).
        operation = _Operation.begin(backend, candidate, using, context, use_profile=False)
        return _point(
            operation,
            (resource.resource_type, action),
            resource.resource_id,
            "subjects",
            types.get(resource.resource_id),
        )

    concrete = [candidate for candidate in candidates if isinstance(candidate, SubjectRef)]
    answers = {candidate: holds(candidate) for candidate in concrete}
    if any(isinstance(candidate, WildcardSubject) for candidate in candidates):
        named_ids = {candidate.subject_id for candidate in concrete} | program.named_ids(
            subject_type
        )
        unnamed = "__rebac_lookup_subjects__"
        while unnamed in named_ids:
            unnamed += "_"
        if holds(SubjectRef.of(subject_type, unnamed)):
            wildcard = WildcardSubject(
                subject_type,
                frozenset(
                    candidate
                    for candidate, allowed in answers.items()
                    if not allowed and not candidate.optional_relation
                ),
            )
            return [
                wildcard,
                *(
                    candidate
                    for candidate, allowed in answers.items()
                    if allowed and candidate.optional_relation
                ),
            ]
    return [candidate for candidate, allowed in answers.items() if allowed]
