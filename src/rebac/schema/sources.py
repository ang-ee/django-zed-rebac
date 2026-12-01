"""Resolve, load and validate app-owned Zed schema sources without loading runtime policy."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, NamedTuple

from ..compile.program import program_errors
from .ast import Relation, Schema
from .parser import parse_zed, subject_relation_errors, validate_schema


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


class SchemaSource(NamedTuple):
    """One installed app's schema source, parsed."""

    app_config: Any
    path: Path
    schema: Schema


@dataclass(frozen=True, slots=True)
class SourceRefusal:
    """One reason ``rebac sync`` refuses the installed sources before it writes.

    ``kind`` names the reason and the fields it fills:

    - ``"unparsable"``: the source of ``package`` does not parse; ``cause`` is
      what the parser raised.
    - ``"invalid"``: the source of ``package`` parses, and ``validate_schema``
      reports ``errors`` in it.
    - ``"duplicate"``: ``package`` declares ``name`` (``definition 'blog/post'``,
      ``caveat 'recent'``), which ``previous`` declares already: an earlier
      app, or the same source a second time.
    - ``"effective"``: the sources together have ``errors``
      (``subject_relation_errors``): a subject relation that names a
      permission, or no relation, of a type another source declares.
    """

    kind: Literal["unparsable", "invalid", "duplicate", "effective"]
    package: str = ""
    errors: tuple[str, ...] = ()
    cause: Exception | None = None
    name: str = ""
    previous: str = ""


class InstalledSources:
    """The installed apps' schema sources: one pass that reads, parses and validates them.

    ``refusals()`` takes the apps in order (the app registry's, unless
    ``app_configs`` gives another) and yields each reason their sources are
    refused, as it meets it: for each app the parse error of its source, or
    else its validation errors and then each definition and caveat an earlier
    source declares; after the last app, the errors of the sources together.
    It is lazy: a caller that stops at the first refusal reads no further
    source, and a source that cannot be read raises where it is reached.
    ``sources`` holds every source that parsed, refused or not, and is complete
    once ``refusals()`` is exhausted.

    ``validate=False`` leaves the two validations out and keeps the parse
    errors and the duplicates, which is what ``rebac build-zed`` refuses.
    """

    def __init__(self, app_configs: Iterable[Any] | None = None, *, validate: bool = True) -> None:
        from django.apps import apps

        self.sources: list[SchemaSource] = []
        self._app_configs = apps.get_app_configs() if app_configs is None else app_configs
        self._validate = validate

    def refusals(self) -> Iterator[SourceRefusal]:
        self.sources = []
        declared: dict[str, str] = {}
        reported: set[str] = set()
        for app_config in self._app_configs:
            path = resolve_schema_path(app_config)
            if path is None:
                continue
            package: str = app_config.name
            text = path.read_text(encoding="utf-8")
            try:
                schema = parse_zed(text)
            except Exception as exc:  # Not every failure of the parser is a ParseError.
                yield SourceRefusal("unparsable", package, cause=exc)
                continue
            self.sources.append(SchemaSource(app_config, path, schema))
            if self._validate and (errors := validate_schema(schema)):
                reported.update(errors)
                yield SourceRefusal("invalid", package, errors=tuple(errors))
            for name in (
                *(f"definition {definition.resource_type!r}" for definition in schema.definitions),
                *(f"caveat {caveat.name!r}" for caveat in schema.caveats),
            ):
                previous = declared.get(name)
                if previous is None:
                    declared[name] = package
                else:
                    yield SourceRefusal("duplicate", package, name=name, previous=previous)
        if self._validate:
            effective = Schema(
                definitions=[
                    definition
                    for source in self.sources
                    for definition in source.schema.definitions
                ],
                caveats=[caveat for source in self.sources for caveat in source.schema.caveats],
            )
            # A source's own errors are its own refusal; together they are not reported again.
            errors = [
                error for error in subject_relation_errors(effective) if error not in reported
            ]
            if not errors:
                # What the compiler refuses (rebac.E016), which sync refuses when it writes.
                errors = [str(issue.msg) for issue in program_errors(effective)]
            if errors:
                yield SourceRefusal("effective", errors=tuple(errors))


def declared_relations() -> dict[tuple[str, str], Relation] | None:
    """The relations the installed apps' sources declare, by resource type and name.

    ``None`` when a source cannot be read or parsed: what the code declares is
    then unknown, and ``rebac sync`` reports why.
    """
    installed = InstalledSources(validate=False)
    try:
        if any(refusal.kind == "unparsable" for refusal in installed.refusals()):
            return None
    except Exception:
        return None
    return {
        (definition.resource_type, relation.name): relation
        for source in installed.sources
        for definition in source.schema.definitions
        for relation in definition.relations
    }
