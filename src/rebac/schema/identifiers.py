"""SpiceDB identifier diagnostics; legacy local names remain parseable.

The authority is SpiceDB v1.57.1's core.proto and schemadsl lexer/compiler,
checked against WriteSchema. Caveats have a distinct, broader naming grammar.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

from .ast import PermArrow, PermBinOp, PermExpr, PermRef, Schema

_NAME = re.compile(r"[a-z][a-z0-9_]{1,62}[a-z0-9]")
_RESERVED = frozenset({"definition", "relation", "permission", "caveat", "with", "nil"})


def _rules(name: str, kind: str) -> list[str]:
    parts = name.split("/")
    rules = [
        f"segment {part!r} is a reserved SpiceDB keyword" for part in parts if part in _RESERVED
    ]
    if kind == "caveat":
        return rules
    path = kind in {"definition", "subject type"}
    if path and len(name) > 128:
        rules.append("a type path must be at most 128 characters")
    if not path and len(parts) != 1:
        rules.append("relation/permission names cannot contain slashes")
    for index, part in enumerate(parts):
        limit = 63 if kind == "subject type" and index < len(parts) - 1 else 64
        if not _NAME.fullmatch(part) or len(part) > limit:
            rules.append(
                f"segment {part!r} must have 3-{limit} ASCII characters, start with a lowercase "
                "letter, contain only lowercase letters, digits or underscores, "
                "and end with a lowercase letter or digit"
            )
    return rules


def _references(expr: PermExpr) -> Iterator[str]:
    if isinstance(expr, PermRef):
        yield expr.name
    elif isinstance(expr, PermArrow):
        yield expr.via
        yield expr.target
    elif isinstance(expr, PermBinOp):
        yield from _references(expr.left)
        yield from _references(expr.right)


def identifier_warnings(schema: Schema) -> list[str]:
    """One diagnostic per offending identifier and role, shared by all checks."""
    names: set[tuple[str, str]] = set()
    for caveat in schema.caveats:
        names.add(("caveat", caveat.name))
    for definition in schema.definitions:
        names.add(("definition", definition.resource_type))
        for relation in definition.relations:
            names.add(("relation", relation.name))
            for subject in relation.allowed_subjects:
                names.add(("subject type", subject.type))
                if subject.relation:
                    names.add(("relation reference", subject.relation))
                if subject.with_caveat:
                    names.add(("caveat", subject.with_caveat))
        for permission in definition.permissions:
            names.add(("permission", permission.name))
            names.update(
                ("expression reference", name) for name in _references(permission.expression)
            )
    return [
        f"{kind.capitalize()} identifier {name!r}: {'; '.join(rules)}. "
        "SpiceDB export will refuse this identifier."
        for kind, name in sorted(names)
        if (rules := _rules(name, kind))
    ]
