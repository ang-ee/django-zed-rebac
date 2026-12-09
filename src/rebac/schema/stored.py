"""The stored baseline decoder, shared by readers and policy-write inspection."""

from dataclasses import dataclass, field

from django.db.models import Prefetch

from ..errors import SchemaError
from .ast import (
    AllowedSubject,
    Caveat,
    CaveatParam,
    Definition,
    Permission,
    PermNil,
    Relation,
    Schema,
    backing_from_dict,
)
from .graph import Key
from .parser import parse_permission_expression


@dataclass
class StoredSchema:
    schema: Schema = field(default_factory=Schema)
    permission_targets: dict[int, Key] = field(default_factory=dict)
    caveat_targets: dict[int, str] = field(default_factory=dict)
    errors: dict[Key, str] = field(default_factory=dict)


def decode_subjects(value: object) -> tuple[AllowedSubject, ...]:
    """Decode the persisted subject shapes or report a policy error, never TypeError."""
    if not isinstance(value, list):
        raise SchemaError("invalid stored allowed_subjects: expected a list")
    result = []
    for item in value:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("type"), str)
            or not item["type"]
            or any(
                not isinstance(item.get(key, ""), str) for key in ("relation", "with_caveat", "id")
            )
            or not isinstance(item.get("wildcard", False), bool)
        ):
            raise SchemaError("invalid stored allowed_subjects: malformed subject shape")
        result.append(
            AllowedSubject(
                type=item["type"],
                relation=item.get("relation", ""),
                wildcard=item.get("wildcard", False),
                with_caveat=item.get("with_caveat", ""),
                id=item.get("id", ""),
            )
        )
    return tuple(result)


def load_stored_schema(using: str, *, for_policy_write: bool = False) -> StoredSchema:
    """Decode one baseline for readers and writers; keep write-inspection errors explicit.

    The owner can authorize a repair or removal of the affected override after
    seeing the resulting state. Normal readers always reject malformed rows.
    """
    from ..models import SchemaCaveat, SchemaDefinition, SchemaPermission, SchemaRelation

    # Bake the per-relation order_by into Prefetch so the prefetch cache
    # is reused; a bare `d.relations.all().order_by(...)` per definition
    # is N+1 on schema load.
    result = StoredSchema()
    defs: list[Definition] = []
    defs_qs = (
        SchemaDefinition.objects.using(using)
        .prefetch_related(
            Prefetch("relations", queryset=SchemaRelation.objects.using(using).order_by("name")),
        )
        .prefetch_related(
            Prefetch(
                "permissions", queryset=SchemaPermission.objects.using(using).order_by("name")
            ),
        )
        .order_by("resource_type")
    )
    for d in defs_qs:
        relations = []
        for r in d.relations.all():
            key = (d.resource_type, r.name)
            try:
                allowed = decode_subjects(r.allowed_subjects)
            except SchemaError as exc:
                if not for_policy_write:
                    raise SchemaError(f"{key[0]}#{key[1]}: {exc}") from exc
                result.errors[key] = str(exc)
                allowed = ()
            try:
                backing = backing_from_dict(r.backing)
            except (TypeError, ValueError, KeyError) as exc:
                message = f"invalid relation backing: {exc}"
                if not for_policy_write:
                    raise SchemaError(f"{d.resource_type}#{r.name}: {message}") from exc
                result.errors[key] = message
                backing = None
            relations.append(Relation(r.name, allowed, r.with_expiration, backing))
        permissions: list[Permission] = []
        for p in d.permissions.all():
            result.permission_targets[p.pk] = (d.resource_type, p.name)
            try:
                expr = parse_permission_expression(p.expression)
            except SchemaError as exc:
                if not for_policy_write:
                    raise
                result.errors[d.resource_type, p.name] = str(exc)
                expr = PermNil()
            permissions.append(Permission(p.name, expr, p.expression))
        defs.append(Definition(d.resource_type, tuple(relations), tuple(permissions)))

    caveats = []
    for c in SchemaCaveat.objects.using(using).order_by("name"):
        result.caveat_targets[c.pk] = c.name
        try:
            params = tuple(CaveatParam(p["name"], p["type"]) for p in (c.params or []))
        except (TypeError, ValueError, KeyError) as exc:
            if not for_policy_write:
                raise SchemaError(f"Caveat {c.name}: invalid stored parameters") from exc
            result.errors["caveat", c.name] = "invalid stored parameters"
            params = ()
        caveats.append(Caveat(c.name, params, c.expression))

    result.schema = Schema(definitions=defs, caveats=caveats)
    return result
