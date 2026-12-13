"""Lazy, actor-explicit Django permission projections."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, cast

from django.db import models
from django.db.models.expressions import BaseExpression, Col
from django.utils.functional import cached_property

from ._id import model_identity_fields, resource_id_attr
from .actors import ActorLike, enforcing, is_anonymous_actor, to_subject_ref
from .compile import ctes
from .resources import model_for_subject_type, model_resource_type
from .types import SubjectRef


@dataclass(frozen=True, slots=True)
class SubjectIdentity:
    """An explicit registered subject type with a native Django identity operand."""

    subject_type: str
    identity: models.F


def permission_expression(
    model: type[models.Model], action: str, *, actor: ActorLike | SubjectIdentity
) -> models.Expression:
    """Project whether ``actor`` definitely holds ``action`` on each row, as a Boolean.

    The explicit actor is captured now; an ambient actor or sudo never grants
    through it. Nothing is read at construction: the executing database and
    the policy bind when the projection's SQL is compiled, which reads the
    schema revision, unless an evaluator scope has pinned it, and the
    permission's caveat-verdict rows, and inside an evaluator scope decides
    whether the actor holds the permission's constant arms (docs/ARCHITECTURE.md
    § Inline permission scopes). The owner must be the query's model, its
    proxy equivalent or a multi-table ancestor. A ``SubjectIdentity`` supplies a
    row's native subject operand and requires a query of the owner or its proxy.
    Denied, conditional and SQL NULL answers project false.
    """
    if not action:
        raise ValueError("permission_expression() requires an action")
    if model_resource_type(model) is None:
        raise ValueError("permission_expression() requires a REBAC resource model")
    model_identity_fields(model, resource_id_attr(model))
    if isinstance(actor, SubjectIdentity):
        if model_for_subject_type(actor.subject_type) is None or is_anonymous_actor(
            SubjectRef.of(actor.subject_type, "*")
        ):
            raise ValueError("SubjectIdentity requires a registered concrete subject type")
        if type(actor.identity) not in (models.F, models.OuterRef):
            raise TypeError("SubjectIdentity requires an F or OuterRef identity column")
        return _Permission(model, action, SubjectRef.of(actor.subject_type, ""), actor.identity)
    return _Permission(model, action, to_subject_ref(actor))


class _Permission(models.Expression):
    @cached_property
    def contains_subquery(self) -> bool:
        return True

    def __init__(
        self,
        model: type[models.Model],
        action: str,
        actor: SubjectRef,
        actor_identity: models.F | BaseExpression | None = None,
    ) -> None:
        super().__init__(output_field=models.BooleanField())
        self.model = model
        self.action = action
        self.actor = actor
        self.actor_identity = actor_identity
        # Not ``identity``: Django's ``Expression`` compares and hashes by that name.
        self.row_identity: Any = models.F(resource_id_attr(model))
        self.owner_lookup = "pk"
        self.row_model: type[models.Model] | None = None

    def get_source_expressions(self) -> list[Any]:
        return [self.row_identity, self.actor_identity]

    def set_source_expressions(self, exprs: Any) -> None:
        self.row_identity, self.actor_identity = exprs

    def resolve_expression(
        self,
        query: Any = None,
        allow_joins: bool = True,
        reuse: Any = None,
        summarize: bool = False,
        for_save: bool = False,
    ) -> Any:
        if self.row_model is not None:
            return super().resolve_expression(query, allow_joins, reuse, summarize, for_save)
        row_model = getattr(query, "model", None)
        if row_model is None:
            raise ValueError("A permission expression requires a model query")
        if row_model._meta.concrete_model is self.model._meta.concrete_model:
            path: list[str] = []
        elif self.model in row_model._meta.get_parent_list():
            if self.actor_identity is not None:
                raise ValueError(
                    "SubjectIdentity requires the permission owner's query, not a multi-table child"
                )
            path = [part.join_field.name for part in row_model._meta.get_path_to_parent(self.model)]
        else:
            raise ValueError(
                f"Permission owner {self.model.__name__} is not an ancestor of {row_model.__name__}"
            )
        clone = self.copy()
        clone.row_model = row_model
        clone.owner_lookup = "__".join([*path, "pk"])
        clone.row_identity = models.F("__".join([*path, resource_id_attr(self.model)]))
        return super(_Permission, clone).resolve_expression(
            query, allow_joins, reuse, summarize, for_save
        )

    def as_sql(self, compiler: Any, connection: Any) -> Any:
        from .backends import backend
        from .managers import RebacQuerySet

        if self.row_model is None:
            raise ValueError("Resolve a permission expression into its model query first")
        if self.actor_identity is not None:
            if type(self.actor_identity) is not Col:
                raise TypeError("SubjectIdentity must resolve to a database column")
            if not enforcing():
                return compiler.compile(models.Value(True, output_field=models.BooleanField()))
            from .compile.read import correlated_scope_expression

            return compiler.compile(
                correlated_scope_expression(
                    backend=backend(),
                    model=self.model,
                    action=self.action,
                    using=connection.alias,
                    subject_type=self.actor.subject_type,
                    resource=self.row_identity,
                    identity=cast(models.Expression, self.actor_identity),
                ).resolve_expression(compiler.query)
            )
        with ctes.isolated():
            using = connection.alias
            active = backend()
            condition: BaseExpression | None = None
            if self.row_model._meta.concrete_model is self.model._meta.concrete_model:
                condition = active.permission_expression(
                    model=self.model,
                    subject=self.actor,
                    action=self.action,
                    using=using,
                    identity=self.row_identity,
                )
            if condition is None:
                rows = self.model._default_manager.all().using(using)
                if not isinstance(rows, RebacQuerySet):
                    rows = RebacQuerySet(model=self.model, query=rows.query.clone(), using=using)
                rows = (
                    rows.with_actor(self.actor)
                    .with_action(self.action)
                    ._scoped_for_aggregate(origin="other")
                )
                condition = models.Exists(rows.filter(pk=models.OuterRef(self.owner_lookup)))
            expression = models.Case(
                models.When(condition, then=models.Value(True)),
                default=models.Value(False),
                output_field=models.BooleanField(),
            ).resolve_expression(compiler.query)
        return compiler.compile(cast(models.Expression, expression))
