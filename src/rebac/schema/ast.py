"""AST nodes for the .zed schema language.

The expression operators bind in this order (per SpiceDB):

    +   union          ← binds tightest
    &   intersection
    -   exclusion      ← binds loosest

The compiler always emits explicit parentheses for compound expressions —
single-line schema fragments without parens are a footgun even when they parse.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeGuard, cast

if TYPE_CHECKING:
    from django.core.validators import RegexValidator

BUILTIN_ACTOR_TYPES = frozenset({"anonymous", "authenticated"})


@dataclass(frozen=True, slots=True)
class AllowedSubject:
    """One subject term in a relation's type union.

    Four shapes are representable, in order of specificity:

    - ``auth/user`` → ``type="auth/user"`` (any user)
    - ``auth/user:*`` → ``type="auth/user", wildcard=True`` (the wildcard subject)
    - ``auth/group#member`` → ``type="auth/group", relation="member"`` (any group's member)
    - ``platform/role:admin#member`` → ``type="platform/role", id="admin", relation="member"``
      (members of one specific resource id — the canonical pattern for
      universal admin roles)
    """

    type: str
    relation: str = ""  # subject set, e.g. group#member
    wildcard: bool = False  # `auth/user:*`
    with_caveat: str = ""  # caveat the subject is bound by
    # Specific resource id, e.g. `platform/role:admin#member`. Constrained at
    # parse time to identifier shape — `[A-Za-z_][A-Za-z0-9_]*` — even though
    # the runtime `Relationship.resource_id` column accepts the broader
    # SpiceDB object-id grammar. The schema-side restriction matches the
    # universal-admin pattern's actual usage (`role:admin`,
    # `role:object_viewer`) and keeps the tokenizer simple. Relationship rows
    # may still carry numeric or hyphenated ids — the schema just can't
    # name-check them.
    id: str = ""


@dataclass(frozen=True, slots=True)
class FieldBinding:
    """A Django relation path with source-model predicates.

    ``path`` is a Django lookup path from the declaring model to the single
    allowed subject model (``folder``, ``membership__user``), or a declaring
    model's GenericForeignKey when ``generic`` is true; ``filters`` are
    source-model lookups applied in the same join, shared by all generic arms.
    """

    path: str
    filters: tuple[tuple[str, Any], ...] = ()
    generic: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "filters", tuple(sorted(self.filters, key=lambda item: item[0])))

    def __repr__(self) -> str:
        # Manual schema revisions include the AST representation. An absent
        # marker must not change existing revisions, fences or SQL fingerprints.
        marker = ", generic=True" if self.generic else ""
        return f"FieldBinding(path={self.path!r}, filters={self.filters!r}{marker})"


@dataclass(frozen=True, slots=True)
class AttributeBinding:
    """Live container membership from a scalar field on the subject model.

    With resource/value, only that fixed container is derived; other IDs keep
    stored tuples. Without them the subject field determines the container ID.
    """

    field: str
    resource: str | None = None
    value: Any = None
    filters: tuple[tuple[str, Any], ...] = ()


@dataclass(frozen=True, slots=True)
class ConstBinding:
    """A synthetic fixed target, optionally restricted by source-column filters.

    Declared with ``// rebac:const=<id>`` on a single-subject relation: every
    object of the declaring type behaves as if it held
    ``<relation>@<subject_type>:<id>``, with no stored tuple and no model field.
    It is the schema-level "static relationship" SpiceDB never shipped (issue
    #346 / #1266); the local backend synthesises the edge at evaluation time, so
    a tuple-only backend would have to materialise it instead.
    The JSON directive form accepts scalar ``filters``; only matching source
    rows carry the edge. Empty filters preserve the bare-ID semantics.
    """

    target_id: str
    filters: tuple[tuple[str, Any], ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "filters", tuple(sorted(self.filters, key=lambda item: item[0])))


@dataclass(frozen=True, slots=True)
class LineageBinding:
    """A canonical decimal path, its parent, and the scope shared by ancestors."""

    path: str
    parent: str
    width: int
    scope: tuple[str, ...] = ()
    segment: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "scope", tuple(sorted(set(self.scope))))

    def path_validator(self) -> RegexValidator:
        """Django field validator for canonical shape; writes also check parent and identity."""
        from django.core.validators import RegexValidator

        return RegexValidator(
            regex=rf"\A(?:|/(?:[0-9]{{{self.width}}}/)+)\Z",
            message=f"Use '/' followed by {self.width}-digit decimal segments ending in '/', or an empty path.",
            code="invalid_lineage_path",
        )


Backing = FieldBinding | ConstBinding | AttributeBinding | LineageBinding


@dataclass(frozen=True, slots=True)
class Relation:
    name: str
    allowed_subjects: tuple[AllowedSubject, ...]
    with_expiration: bool = False
    backing: Backing | None = None

    def has_backing(self, resource_id: str | None = None) -> bool:
        """Whether the relation is live-backed for this resource scope.

        An omitted ID is an unqualified scope and therefore includes a fixed
        attribute's derived anchor. Concrete non-anchor IDs retain stored
        tuples.
        """

        if self.backing is None:
            return False
        if (
            resource_id is not None
            and isinstance(self.backing, AttributeBinding)
            and self.backing.resource is not None
        ):
            return resource_id == self.backing.resource
        return True


def _is_lookup_path(value: object) -> TypeGuard[str]:
    """Whether ``value`` is a Django lookup path: identifier segments joined by ``__``.

    Segments follow Python's identifier rule (Django field names are Python
    identifiers, Unicode included); an empty segment (``a____b``) is rejected
    because Django would raise ``FieldError`` on it.
    """
    return isinstance(value, str) and all(part.isidentifier() for part in value.split("__"))


def _binding_filters(value: Any) -> tuple[tuple[str, Any], ...]:
    """Validate immutable, deterministic scalar ORM predicates."""

    if not isinstance(value, dict):
        raise ValueError("backing filters must be a JSON object")
    for key, item in value.items():
        if not _is_lookup_path(key):
            raise ValueError("backing filters require ORM lookup names")
        if item is not None and not isinstance(item, (str, int, float, bool)):
            raise ValueError("backing filter values must be JSON scalars")
        if isinstance(item, float) and not math.isfinite(item):
            raise ValueError("backing filter values must be finite")
    return tuple(sorted(value.items()))


def _field_name(value: object) -> bool:
    """A model field's own name: an identifier that traverses no relation."""
    return isinstance(value, str) and value.isidentifier() and "__" not in value


def _lineage_from_dict(value: dict[str, Any]) -> LineageBinding:
    if set(value) - {"kind", "path", "parent", "scope", "width", "segment"}:
        raise ValueError("unknown lineage backing fields")
    names: dict[str, str] = {}
    for key in ("path", "parent"):
        name = value.get(key)
        if not _field_name(name):
            raise ValueError(f"lineage backing requires a {key} field name")
        assert isinstance(name, str)
        names[key] = name
    scope = value.get("scope", [])
    if not isinstance(scope, (list, tuple)) or not all(_field_name(name) for name in scope):
        raise ValueError("lineage backing scope must be a list of field names")
    if len(set(scope)) != len(scope):
        raise ValueError("lineage backing scope names a field twice")
    if {names["path"], names["parent"]} & set(scope) or names["path"] == names["parent"]:
        raise ValueError("lineage backing path, parent and scope must name different fields")
    width = value.get("width")
    if type(width) is not int or width < 1:
        raise ValueError('lineage backing requires width: add "width":12 (a positive integer)')
    segment = value.get("segment")
    if "segment" in value and not _field_name(segment):
        raise ValueError("lineage backing segment must name an integer field")
    return LineageBinding(
        path=names["path"],
        parent=names["parent"],
        width=width,
        scope=tuple(scope),
        segment=segment,
    )


def backing_from_dict(
    value: dict[str, Any] | None,
) -> Backing | None:
    """Decode and validate the native persisted relation-backing contract."""

    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("relation backing must be a JSON object")
    kind = value.get("kind", "fk")
    if kind == "lineage":
        return _lineage_from_dict(value)
    if kind == "const":
        if set(value) - {"kind", "target_id", "filters"}:
            raise ValueError("unknown constant backing fields")
        target = value.get("target_id")
        if not isinstance(target, str) or not re.fullmatch(r"[A-Za-z0-9/_|=+-]{1,1024}", target):
            raise ValueError("constant backing requires a concrete object ID")
        return ConstBinding(target_id=target, filters=_binding_filters(value.get("filters", {})))
    if kind == "fk":
        if set(value) - {"kind", "path", "filters", "generic"}:
            raise ValueError("unknown field backing fields")
        path = value.get("path")
        if not _is_lookup_path(path):
            raise ValueError("field backing requires a Django relation path")
        generic = value.get("generic", False)
        if not isinstance(generic, bool):
            raise ValueError("field backing generic must be a boolean")
        return FieldBinding(
            path=path, filters=_binding_filters(value.get("filters", {})), generic=generic
        )
    if kind == "attribute":
        if set(value) - {"kind", "field", "resource", "value", "filters"}:
            raise ValueError("unknown attribute backing fields")
        name = value.get("field")
        if not isinstance(name, str) or not name.isidentifier():
            raise ValueError("attribute backing requires a scalar field name")
        if ("resource" in value) != ("value" in value):
            raise ValueError("attribute backing resource and value must appear together")
        resource = value.get("resource")
        if "resource" in value:
            if not isinstance(resource, str) or not re.fullmatch(
                r"[A-Za-z0-9/_|=+-]{1,1024}", resource
            ):
                raise ValueError("attribute backing requires a concrete resource ID")
            _binding_filters({"value": value["value"]})
        return AttributeBinding(
            field=name,
            resource=cast(str | None, resource),
            value=value.get("value"),
            filters=_binding_filters(value.get("filters", {})),
        )
    raise ValueError(f"unsupported relation backing kind {kind!r}")


def backing_to_dict(
    backing: Backing | None,
) -> dict[str, Any] | None:
    """Encode one backing without losing filters, fixed IDs, or false/null values.

    The ``kind`` key is the persisted discriminator; the AST discriminates by
    class. Consumers of ``SchemaRelation.backing`` read this shape.
    """

    if backing is None:
        return None
    if isinstance(backing, LineageBinding):
        lineage: dict[str, Any] = {
            "kind": "lineage",
            "path": backing.path,
            "parent": backing.parent,
        }
        if backing.scope:
            lineage["scope"] = list(backing.scope)
        lineage["width"] = backing.width
        if backing.segment is not None:
            lineage["segment"] = backing.segment
        return lineage
    if isinstance(backing, ConstBinding):
        result: dict[str, Any] = {"kind": "const", "target_id": backing.target_id}
    elif isinstance(backing, FieldBinding):
        result = {"kind": "fk", "path": backing.path}
        if backing.generic:
            result["generic"] = True
    elif isinstance(backing, AttributeBinding):
        result = {"kind": "attribute", "field": backing.field}
        if backing.resource is not None:
            result.update(resource=backing.resource, value=backing.value)
    else:
        raise TypeError(f"unsupported backing {type(backing).__name__}")
    if backing.filters:
        result["filters"] = dict(backing.filters)
    return result


# ---------- Permission expression AST ----------


@dataclass(frozen=True, slots=True)
class PermRef:
    """Reference to a relation or another permission on the same definition."""

    name: str


@dataclass(frozen=True, slots=True)
class PermArrow:
    """`relation->permission` — walk through `relation`, evaluate `permission` there."""

    via: str  # the relation to walk
    target: str  # the permission to check on the target


@dataclass(frozen=True, slots=True)
class PermBinOp:
    """`+` (union), `&` (intersection), `-` (exclusion)."""

    op: str  # "+" | "&" | "-"
    left: PermExpr
    right: PermExpr


@dataclass(frozen=True, slots=True)
class PermNil:
    """The `nil` literal — never satisfied."""


PermExpr = PermRef | PermArrow | PermBinOp | PermNil


@dataclass(frozen=True, slots=True)
class Permission:
    name: str
    expression: PermExpr
    raw_text: str = ""


# ---------- Caveat AST ----------


@dataclass(frozen=True, slots=True)
class CaveatParam:
    name: str
    type: str


@dataclass(frozen=True, slots=True)
class Caveat:
    name: str
    params: tuple[CaveatParam, ...]
    expression: str  # raw CEL — evaluation is the backend's job


# ---------- Definition / Schema ----------


@dataclass(frozen=True, slots=True)
class Definition:
    resource_type: str
    relations: tuple[Relation, ...]
    permissions: tuple[Permission, ...]

    def extend(
        self,
        *,
        relations: Sequence[Relation] = (),
        permission_arms: Sequence[Permission] = (),
    ) -> Definition:
        """Add relations and union permission arms without mutating this definition.

        Existing declaration names cannot be reused; every permission arm must
        target an existing permission. Operand order follows contribution order.
        """
        all_relations = {relation.name: relation for relation in self.relations}
        permissions = {permission.name: permission for permission in self.permissions}
        for relation in relations:
            if relation.name in all_relations or relation.name in permissions:
                raise ValueError(
                    f"relation {self.resource_type}#{relation.name!r} already declared"
                )
            all_relations[relation.name] = relation
        for arm in permission_arms:
            current = permissions.get(arm.name)
            if current is None:
                raise ValueError(f"permission {self.resource_type}#{arm.name!r} is not declared")
            permissions[arm.name] = Permission(
                arm.name, PermBinOp("+", current.expression, arm.expression)
            )
        return Definition(
            self.resource_type,
            tuple(sorted(all_relations.values(), key=lambda relation: relation.name)),
            tuple(sorted(permissions.values(), key=lambda permission: permission.name)),
        )


# What a name means where the compiler reads it. The permission compiler, the reachability
# its program and its caveat verdicts follow (compile.program, compile.conditions), and the
# union arms structural prefetch proves an edge from, which the bounded walk's "prove" mode
# reads too (structural._union_arms), resolve names through these two.


def is_builtin_reference(name: str) -> bool:
    """Whether ``name``, named inside a permission expression, is a built-in test of the actor.

    ``authenticated`` and ``anonymous`` there are the actor's state, whatever the
    definition declares under those names.
    """
    return name in BUILTIN_ACTOR_TYPES


def member(definition: Definition, name: str) -> Relation | Permission | None:
    """What ``name`` is on ``definition`` where it is checked or an arrow leads to it.

    Its relation, else its permission, else nothing, which grants nothing. A built-in
    name is a member like any other here: only inside an expression is it the actor's
    state (``is_builtin_reference``).
    """
    for relation in definition.relations:
        if relation.name == name:
            return relation
    for permission in definition.permissions:
        if permission.name == name:
            return permission
    return None


@dataclass
class Schema:
    """Top-level parsed schema."""

    definitions: list[Definition] = field(default_factory=list)
    caveats: list[Caveat] = field(default_factory=list)
    directives: list[str] = field(default_factory=list)
    headers: dict[str, str] = field(default_factory=dict)

    def get_definition(self, resource_type: str) -> Definition | None:
        for d in self.definitions:
            if d.resource_type == resource_type:
                return d
        return None

    def all_relations(self, resource_type: str) -> Sequence[Relation]:
        d = self.get_definition(resource_type)
        return d.relations if d else ()

    def get_permission(self, resource_type: str, name: str) -> Permission | None:
        d = self.get_definition(resource_type)
        if not d:
            return None
        for p in d.permissions:
            if p.name == name:
                return p
        return None

    def get_caveat(self, name: str) -> Caveat | None:
        for c in self.caveats:
            if c.name == name:
                return c
        return None
