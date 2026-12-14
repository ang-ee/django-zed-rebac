"""SpiceDB-native .zed schema parser + AST + compiler."""

from __future__ import annotations

from .ast import (
    AllowedSubject,
    AttributeBinding,
    Backing,
    Caveat,
    CaveatParam,
    ConstBinding,
    Definition,
    FieldBinding,
    LineageBinding,
    PermArrow,
    PermBinOp,
    PermExpr,
    Permission,
    PermNil,
    PermRef,
    Relation,
    Schema,
)
from .introspection import (
    PermissionSources,
    accessible_is_exact,
    live_backed_resource_types,
    named_object_refs,
    permission_object_sources,
    permission_sources,
    permissions_reaching_relation,
    relation_dependencies,
    relation_is_writable,
)
from .parser import ParseError, parse_permission_expression, parse_zed, validate_schema
from .rendering import render_allowed_subject, render_zed
from .sources import resolve_schema_path
from .walker import (
    field_gated_actions,
    find_permission,
    find_relation,
    subject_allowed_by_relation,
)

__all__ = [
    "AllowedSubject",
    "AttributeBinding",
    "Backing",
    "Caveat",
    "CaveatParam",
    "ConstBinding",
    "Definition",
    "FieldBinding",
    "LineageBinding",
    "ParseError",
    "PermArrow",
    "PermBinOp",
    "PermExpr",
    "PermNil",
    "PermRef",
    "Permission",
    "PermissionSources",
    "Relation",
    "Schema",
    "accessible_is_exact",
    "field_gated_actions",
    "find_permission",
    "find_relation",
    "live_backed_resource_types",
    "named_object_refs",
    "parse_permission_expression",
    "parse_zed",
    "permission_object_sources",
    "permission_sources",
    "permissions_reaching_relation",
    "relation_dependencies",
    "relation_is_writable",
    "render_allowed_subject",
    "render_zed",
    "resolve_schema_path",
    "subject_allowed_by_relation",
    "validate_schema",
]
