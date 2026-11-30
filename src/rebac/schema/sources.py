"""Resolve app-owned Zed schema sources without loading runtime policy."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .ast import Relation


def resolve_schema_path(app_config: Any) -> Path | None:
    """Resolve an app's relative/absolute source; absent/None uses permissions.zed.

    Missing files return None. A path to a directory is a configuration error,
    not an absent source. Read/permission errors remain visible to the caller.
    """
    root = getattr(app_config, "path", None)
    if root is None:
        return None
    declared = getattr(app_config, "rebac_schema", None)
    path = Path(root) / ("permissions.zed" if declared is None else declared)
    if not path.exists():
        return None
    if not path.is_file():
        raise IsADirectoryError(f"REBAC schema source is not a file: {path}")
    return path


def declared_relations() -> dict[tuple[str, str], Relation] | None:
    """The relations the installed apps' sources declare, by resource type and name.

    ``None`` when a source cannot be read or parsed: what the code declares is
    then unknown, and ``rebac sync`` reports why.
    """
    from django.apps import apps

    from .parser import parse_zed

    declared: dict[tuple[str, str], Relation] = {}
    for app_config in apps.get_app_configs():
        try:
            path = resolve_schema_path(app_config)
            if path is None:
                continue
            schema = parse_zed(path.read_text(encoding="utf-8"))
        except Exception:
            return None
        for definition in schema.definitions:
            for relation in definition.relations:
                declared[definition.resource_type, relation.name] = relation
    return declared
