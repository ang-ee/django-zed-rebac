"""System checks registered at app-ready; database reads happen only when invoked."""

from __future__ import annotations

import functools
import logging
from collections.abc import Callable, Iterable, Mapping
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, cast

from django.core import checks
from django.db.utils import DatabaseError

from ._storage import copying_storage, probe_layout
from .conf import (
    _REMOVED,
    _closest_setting,
    _unknown_settings,
    _wrongly_typed_settings,
    _WronglyTyped,
    _WrongSettingType,
    app_settings,
)
from .errors import SchemaError
from .field_visibility import FIELD_DENY_MODES
from .roles import is_role_type
from .schema.ast import Definition
from .schema.identifiers import identifier_warnings
from .schema.sources import InstalledSources, declared_relations

if TYPE_CHECKING:
    from django.db.models import Model

    from .schema.ast import Schema

type _Check = Callable[..., list[checks.CheckMessage]]

# The ids each registered check reports, by function name.
_CHECK_IDS: dict[str, tuple[str, ...]] = {}
# Sync and storage copying defer stored-policy errors; source validation still runs.
_repairing_schema: ContextVar[bool] = ContextVar("rebac_repairing_schema", default=False)


def _register(*tags: str, ids: tuple[str, ...]) -> Callable[[_Check], _Check]:
    """Register a ``rebac`` check under ``tags``; ``ids`` are the ids it reports.

    A check that reads a setting whose value has no safe reading cannot run. It
    then reports that it did not run, once under each of its own ids, at that id's
    level and under its own tags: silencing ``rebac.E028`` does not silence it, and
    a run that selects the check never passes because it was skipped.
    """

    def decorate(check: _Check) -> _Check:
        @functools.wraps(check)
        def guarded(app_configs: Any = None, **kwargs: Any) -> list[checks.CheckMessage]:
            try:
                return check(app_configs, **kwargs)
            except _WrongSettingType as exc:
                return [_not_run(check.__name__, exc.entry, check_id) for check_id in ids]

        checks.register("rebac", *tags)(guarded)
        _CHECK_IDS[check.__name__] = ids
        return guarded

    return decorate


def _not_run(name: str, entry: _WronglyTyped, check_id: str) -> checks.CheckMessage:
    level = checks.Error if ".E" in check_id else checks.Warning
    return level(
        f"{name} did not run, so {check_id} is not checked: {entry.problem()}.",
        hint=f"Write the setting as {entry.expected} ({entry.report}), then run the checks again.",
        id=check_id,
    )


def _type_hint(entry: _WronglyTyped) -> str:
    if entry.expected == "True or False":
        convert = (
            f"a value read from the environment is a str: convert it there, for example "
            f'{entry.name} = os.environ.get("{entry.name}", "{str(entry.default).lower()}")'
            '.lower() in ("1", "true").'
        )
    elif entry.expected == "an int":
        convert = "a value read from the environment is a str: convert it there with int()."
    else:
        convert = "a setting is a Python value, never parsed from text by the library."
    return f"Write {entry.name} as {entry.expected} in the settings module; {convert}"


def _source_check_schemas(
    issues: list[checks.CheckMessage],
) -> tuple[list[Schema], list[Schema]]:
    """One installed-source traversal and stored load for W023 and W024."""
    from .schema.ast import Schema

    installed = InstalledSources()
    try:
        for refusal in installed.refusals():
            messages = refusal.errors or (
                str(refusal.cause)
                if refusal.cause is not None
                else f"Duplicate {refusal.name} in {refusal.previous} and {refusal.package}",
            )
            issues.extend(
                checks.Error(f"{refusal.package or 'effective schema'}: {message}", id="rebac.E029")
                for message in messages
            )
    except OSError as error:
        issues.append(checks.Error(f"Cannot read schema source: {error}", id="rebac.E029"))
    schemas = [
        Schema(
            definitions=[d for source in installed.sources for d in source.schema.definitions],
            caveats=[c for source in installed.sources for c in source.schema.caveats],
        )
    ]
    # Legacy identifier warnings survive other source refusals. Arrow diagnostics
    # need the complete valid source graph, so cannot use a refused partial load.
    arrow_schemas = [] if issues else schemas.copy()
    # Sync may repair a refused stored schema, but compatible legacy names in
    # stored policy should still warn, including a source-less sync --check.
    stored = _schema_for_checks(None if _repairing_schema.get() else issues)
    if stored is not None:
        schemas.append(stored)
        arrow_schemas.append(stored)
    return schemas, arrow_schemas


@_register(ids=("rebac.E029", "rebac.E032", "rebac.W023", "rebac.W024"))
def check_schema_sources(app_configs: Any = None, **kwargs: Any) -> list[checks.CheckMessage]:
    """Validate composed sources once; report identifier and arrow diagnostics."""
    issues: list[checks.CheckMessage] = []
    schemas, arrow_schemas = _source_check_schemas(issues)
    issues.extend(
        checks.Warning(
            message,
            hint="Rename policy and stored relationship references together before a future "
            "version refuses these names; this version keeps accepting legacy identifiers.",
            id="rebac.W023",
        )
        for message in sorted(
            {message for schema in schemas for message in identifier_warnings(schema)}
        )
    )
    issues.extend(_arrow_target_warnings(arrow_schemas))
    issues.extend(_invalid_field_gate_errors(schemas, app_configs))
    return issues


def _invalid_field_gate_errors(
    schemas: Iterable[Schema], app_configs: Any
) -> list[checks.CheckMessage]:
    """Reject gates on virtual fields; unresolved names are ordinary permissions."""
    from django.apps import apps
    from django.core.exceptions import FieldDoesNotExist

    from .resources import model_resource_type

    permissions: dict[str, set[str]] = {}
    for schema in schemas:
        for definition in schema.definitions:
            permissions.setdefault(definition.resource_type, set()).update(
                permission.name for permission in definition.permissions
            )
    configs = apps.get_app_configs() if app_configs is None else app_configs
    issues: list[checks.CheckMessage] = []
    for model in sorted(
        (model for config in configs for model in config.get_models()),
        key=lambda model: model._meta.label_lower,
    ):
        resource_type = model_resource_type(model)
        if resource_type is None:
            continue
        declared = permissions.get(resource_type, set())
        for action in sorted(declared):
            if not action.startswith("read__"):
                continue
            try:
                field = model._meta.get_field(action.removeprefix("read__"))
            except FieldDoesNotExist:
                continue
            if getattr(field, "column", None) is None:
                issues.append(
                    checks.Error(
                        f"{resource_type}#{action} names a field without a column on "
                        f"{model._meta.label} "
                        "and cannot enforce this field-read gate.",
                        hint="Declare read__<key> gates on concrete backing keys, on the "
                        "related or through model where applicable, instead of the virtual field.",
                        obj=model,
                        id="rebac.E032",
                    )
                )
    return issues


@_register(ids=("rebac.E028",))
def check_setting_types(app_configs: Any = None, **kwargs: Any) -> list[checks.CheckMessage]:
    """E028: a setting whose value is not one it accepts.

    Settings with a check of their own (E001, E006, E007, E008, E018) are reported there.
    """
    issues: list[checks.CheckMessage] = []
    for entry in _wrongly_typed_settings():
        if entry.report == "rebac.E028":
            issues.append(
                checks.Error(
                    f"{entry.problem()}: {entry.reading()}.",
                    hint=_type_hint(entry),
                    id="rebac.E028",
                )
            )
    return issues


@_register(ids=("rebac.W017",))
def check_unknown_settings(app_configs: Any = None, **kwargs: Any) -> list[checks.CheckMessage]:
    """W017: a ``REBAC_*`` setting the library does not know, and so does not read.

    A misspelled name is otherwise ignored in silence, and the setting it was meant
    for keeps its default. A setting an earlier release removed is named as that.
    """
    issues: list[checks.CheckMessage] = []
    for name in _unknown_settings():
        if name in _REMOVED:
            issues.append(
                checks.Warning(
                    f"{name} was removed in {_REMOVED[name]} and never had an effect: "
                    "the library did not read it.",
                    hint=f"Remove {name} from the settings.",
                    id="rebac.W017",
                )
            )
            continue
        closest = _closest_setting(name)
        meant = f"Did you mean {closest}? " if closest else ""
        issues.append(
            checks.Warning(
                f"{name} is not a setting of django-zed-rebac: the library reads no setting "
                "of that name, so it has no effect.",
                hint=(
                    f"{meant}Correct the name, or remove the setting. A setting of the "
                    "project's own under the REBAC_ prefix is reported too: give it another "
                    "prefix, or silence rebac.W017."
                ),
                id="rebac.W017",
            )
        )
    return issues


def _schema_for_checks(issues: list[checks.CheckMessage] | None = None) -> Schema | None:
    """Load current schema, allowing Django to migrate an older stored format.

    Legacy built-in collisions are diagnosed here without breaking stored loads.
    Other refused schemas remain strict; the E029 owner requests one diagnostic.
    Pending migrations still defer that diagnostic.
    """
    from django.db import DEFAULT_DB_ALIAS, connections
    from django.db.migrations.executor import MigrationExecutor

    from .backends import backend
    from .schema.parser import builtin_relation_errors

    if app_settings.REBAC_BACKEND != "local":
        return None  # E001 owns invalid selection; schema checks need a backend.
    try:
        try:
            schema = backend().schema()
            if issues is not None and (errors := builtin_relation_errors(schema)):
                executor = MigrationExecutor(connections[DEFAULT_DB_ALIAS])
                if not executor.migration_plan(executor.loader.graph.leaf_nodes("rebac")):
                    issues.append(
                        checks.Error(
                            f"Stored REBAC schema: {'; '.join(errors)}",
                            hint=(
                                "Delete or rename the colliding SchemaRelation rows and migrate "
                                "their tuples, or correct sources and run `python manage.py rebac "
                                "sync --force-overwrite --yes`. This overwrites admin-edited "
                                "baseline rows and deletes every stale row in the selected "
                                "packages, including unmanaged relations and permissions. Plain "
                                "sync may preserve them. Runtime reads keep their previous "
                                "behavior in this version. If storage also needs repair, migrate-storage "
                                "defers stored E029; repair storage first."
                            ),
                            id="rebac.E029",
                        )
                    )
            return schema
        except SchemaError as error:
            executor = MigrationExecutor(connections[DEFAULT_DB_ALIAS])
            targets = executor.loader.graph.leaf_nodes("rebac")
            if not executor.migration_plan(targets):
                if issues is not None:
                    issues.append(
                        checks.Error(
                            f"Stored REBAC schema is refused: {error}",
                            hint="Correct the schema sources and run manage.py rebac sync, then manage.py check.",
                            id="rebac.E029",
                        )
                    )
                return None
            logging.getLogger("rebac.checks").debug(
                "Schema checks deferred until pending REBAC migrations are applied"
            )
            return None
    except (DatabaseError, RuntimeError) as exc:
        logging.getLogger("rebac.checks").debug(
            "Schema checks skipped: schema unavailable (%s)", exc
        )
        return None


@_register(ids=("rebac.E001", "rebac.E006", "rebac.E031", "rebac.W005", "rebac.W022"))
def check_backend_setting(app_configs: Any = None, **kwargs: Any) -> list[checks.CheckMessage]:
    issues: list[checks.CheckMessage] = []
    backend = app_settings.REBAC_BACKEND
    if backend != "local":
        issues.append(
            checks.Error(
                f"REBAC_BACKEND={backend!r} (expected 'local')",
                id="rebac.E001",
            )
        )
    wrong = app_settings.problem("REBAC_LOCAL_BACKEND_STORAGE")
    if wrong is not None:
        issues.append(
            checks.Error(
                f"REBAC_LOCAL_BACKEND_STORAGE={wrong.value!r} (expected 'denormalized' or "
                f"'registry'): {wrong.reading()}, at every query.",
                hint="Write exactly 'denormalized' or 'registry'.",
                id="rebac.E006",
            )
        )
    elif backend == "local":
        layout = app_settings.REBAC_LOCAL_BACKEND_STORAGE
        if layout == "registry":
            issues.append(
                checks.Warning(
                    "REBAC_LOCAL_BACKEND_STORAGE='registry' is deprecated and will be "
                    "removed in 1.0.",
                    id="rebac.W005",
                    hint=(
                        "Stop relationship writes and run `python manage.py rebac migrate-storage "
                        "--to denormalized --database <alias>`; a non-empty destination requires "
                        "--replace, which deletes its rows before copying. Keep writes stopped "
                        "until all processes use REBAC_LOCAL_BACKEND_STORAGE='denormalized'."
                    ),
                )
            )
        if not copying_storage.get():
            issues.extend(_check_storage_rows(layout, kwargs.get("databases")))
    return issues


def _rebac_stores(
    models: Iterable[type[Model]], databases: Iterable[str] | None
) -> list[tuple[str, bool, tuple[type[Model], ...]]]:
    """Aliases, migration permission and models present in each checked store.

    Candidates are the checked databases (Django supplies every connection when
    none is named), else the models' read/write routes. A table is present where
    the app-level migration rule allows it, as RunPython migrations require without
    model hints, or where the model routes even if migrations run elsewhere.
    """
    from django.db import router

    routed = {model: {router.db_for_read(model), router.db_for_write(model)} for model in models}
    candidates = set().union(*routed.values()) if databases is None else set(databases)
    stores = []
    for alias in sorted(candidates):
        migratable = router.allow_migrate(alias, "rebac")
        present = tuple(
            model for model, aliases in routed.items() if migratable or alias in aliases
        )
        if present:
            stores.append((alias, migratable, present))
    return stores


def _check_storage_rows(layout: str, databases: list[str] | None) -> list[checks.CheckMessage]:
    """Probe each migrated store, never count or join its relationship rows."""
    from django.db import connections
    from django.db.migrations.executor import MigrationExecutor

    from .models import Relationship, RelationshipRegistry

    issues: list[checks.CheckMessage] = []
    for alias, _, _ in _rebac_stores((Relationship, RelationshipRegistry), databases):
        try:
            rows = probe_layout(layout, alias)
            if not rows.alternate:
                continue
            executor = MigrationExecutor(connections[alias])
            if executor.migration_plan(executor.loader.graph.leaf_nodes("rebac")):
                continue
        except (DatabaseError, RuntimeError) as exc:
            logging.getLogger("rebac.checks").debug(
                "Storage layout check skipped on %s: tables unavailable (%s)", alias, exc
            )
            continue
        if rows.selected:
            issues.append(
                checks.Warning(
                    rows.message + " The configured table may be a stale or partial copy; "
                    "its grants can differ from the other layout. Only the configured table is read.",
                    hint=rows.warning_hint,
                    id="rebac.W022",
                )
            )
        else:
            issues.append(
                checks.Error(
                    rows.message,
                    hint=rows.repair_hint,
                    id="rebac.E031",
                )
            )
    return issues


@_register(ids=("rebac.E021",))
def check_caveat_dependency(app_configs: Any = None, **kwargs: Any) -> list[checks.CheckMessage]:
    """Report the optional CEL dependency only for installed caveat schemas."""
    from importlib.util import find_spec

    from django.apps import apps

    from .schema import ParseError, parse_zed, resolve_schema_path

    if find_spec("celpy") is not None:
        return []
    for app_config in apps.get_app_configs():
        path = resolve_schema_path(app_config)
        if path is None:
            continue
        try:
            has_caveats = bool(parse_zed(path.read_text(encoding="utf-8")).caveats)
        except OSError, ParseError:
            continue  # The schema parser/check command owns malformed source diagnostics.
        if has_caveats:
            return [
                checks.Error(
                    "Caveat schemas require cel-python; install django-zed-rebac[caveats].",
                    id="rebac.E021",
                )
            ]
    return []


def _schema_on_alias(using: str) -> Schema | None:
    """Alias-specific loading, deferring checks until the schema is readable."""
    from .backends import backend

    try:
        active = backend()
    except ValueError:
        # E001 reports an invalid backend setting; this check needs a backend.
        return None
    try:
        try:
            if active._schema_is_manual:
                return active.schema()
            schema, _deadline = active._load_schema_from_db(using)
            return schema
        except SchemaError:
            # E029 owns the diagnostic; dependent checks cannot inspect this policy.
            return None
    except (DatabaseError, RuntimeError) as exc:
        logging.getLogger("rebac.checks").debug(
            "Schema checks skipped on %s: schema unavailable (%s)", using, exc
        )
    return None


@_register(checks.Tags.database, ids=("rebac.E014", "rebac.E015", "rebac.E016", "rebac.E018"))
def check_policy_models(app_configs: Any = None, **kwargs: Any) -> list[checks.CheckMessage]:
    """E014-E018; all schema I/O is opt-in via database checks."""
    if app_settings.REBAC_BACKEND != "local" or not kwargs.get("databases"):
        return []
    from django.apps import apps
    from django.db import router

    from ._id import resource_id_attr
    from .codec import identity_codec
    from .compile.program import program_errors
    from .models import active_relationship_model
    from .resources import model_for_resource_type
    from .watch import codec_fields, watched_for

    issues: list[checks.CheckMessage] = []
    relationship_model = active_relationship_model()
    relationship_alias = router.db_for_write(relationship_model)
    for using in sorted(set(kwargs["databases"])):
        if not router.allow_migrate_model(using, relationship_model):
            continue
        schema = _schema_on_alias(using)
        if schema is None:
            continue
        watched = watched_for(schema)
        fields = {
            (model._meta.label_lower, attr): (model, attr) for model, attr in codec_fields(schema)
        }
        scoped = {
            model._meta.label_lower: model for model in apps.get_models() if _is_rebac_bound(model)
        }
        for model in scoped.values():
            attr = resource_id_attr(model)
            fields[model._meta.label_lower, attr] = (model, attr)
        for key in sorted(fields):
            model, attr = fields[key]
            try:
                identity_codec(model, attr)
            except SchemaError as exc:
                issues.append(
                    checks.Error(
                        f"{model._meta.label}.{attr}: identity cannot be compared with stored tuples: {exc}",
                        obj=model,
                        id="rebac.E014",
                    )
                )
        models_to_check = dict(scoped)
        for label, watch in sorted(watched.items()):
            models_to_check[label] = watch.model
        for definition in schema.definitions:
            resource_model = model_for_resource_type(definition.resource_type)
            if resource_model is not None:
                models_to_check[resource_model._meta.label_lower] = resource_model
        for _label, model in sorted(models_to_check.items()):
            write_alias = router.db_for_write(model)
            if write_alias != relationship_alias:
                issues.append(
                    checks.Error(
                        f"{model._meta.label} routes writes to {write_alias!r}; "
                        f"relationships use {relationship_alias!r}. "
                        "Models a permission reads must share the relationship database alias.",
                        obj=model,
                        id="rebac.E015",
                    )
                )
        from .signals import tracked_model, tracked_through

        for label, watch in sorted(watched.items()):
            if not tracked_model(watch.model) and not tracked_through(watch.model):
                issues.append(
                    checks.Error(
                        f"{label} is on a permission backing path but has no write owner or tracking.",
                        hint="Use RebacMixin/RebacTrackedMixin, or list the third-party model in "
                        "REBAC_TRACKED_MODELS, so that writes to it are gated.",
                        obj=label,
                        id="rebac.E018",
                    )
                )
        if not _repairing_schema.get():
            issues.extend(program_errors(schema))
    # Model/schema diagnostics may be identical on multiple explicitly checked aliases.
    unique: list[checks.CheckMessage] = []
    for issue in issues:
        if issue not in unique:
            unique.append(issue)
    return unique


@_register(ids=("rebac.W011",))
def check_permissions_enforced(app_configs: Any = None, **kwargs: Any) -> list[checks.CheckMessage]:
    """W011: the deployment enforces no permission."""
    if app_settings.REBAC_ENABLED:
        return []
    return [
        checks.Warning(
            "REBAC_ENABLED is False: no permission is checked. Every caller, "
            "signed in or not, reads and writes every row.",
            id="rebac.W011",
            hint=(
                "This is for a deployment with one trusted user, or for measuring an "
                "application's queries without the library's. Remove the setting to enforce "
                "the policy; silence the warning with SILENCED_SYSTEM_CHECKS = ['rebac.W011']."
            ),
        )
    ]


@_register(ids=("rebac.E008", "rebac.W008"))
def check_field_read_mode_setting(
    app_configs: Any = None, **kwargs: Any
) -> list[checks.CheckMessage]:
    mode = app_settings.REBAC_FIELD_READ_MODE
    issues: list[checks.CheckMessage] = []
    if mode not in FIELD_DENY_MODES:
        expected = ", ".join(repr(v) for v in sorted(FIELD_DENY_MODES))
        issues.append(
            checks.Error(
                f"REBAC_FIELD_READ_MODE={mode!r} (expected one of {expected})",
                id="rebac.E008",
            )
        )
        return issues
    if mode == "raise":
        issues.append(
            checks.Warning(
                "REBAC_FIELD_READ_MODE='raise' is reserved for the 1.x "
                "descriptor-based protected-fields tier; it currently "
                "degrades to 'redact'.",
                id="rebac.W008",
            )
        )
    return issues


class _ArrowTargetWarning(checks.Warning):
    def is_silenced(self) -> bool:
        from django.conf import settings

        keys = {f"{self.id}:{self.obj}", f"{self.id}:{str(self.obj).partition('->')[0]}"}
        return super().is_silenced() or bool(keys.intersection(settings.SILENCED_SYSTEM_CHECKS))


def _arrow_target_warnings(schemas: list[Schema]) -> list[checks.CheckMessage]:
    """Missing arrow targets are empty arms in baseline policy, for every kind."""
    from .schema.parser import missing_arrow_targets

    found: dict[tuple[str, str, str], tuple[set[str], set[str]]] = {}
    for schema in schemas:
        for definition in schema.definitions:
            for permission in definition.permissions:
                for via, target, missing in sorted(
                    missing_arrow_targets(schema, definition, permission.expression)
                ):
                    types, permissions = found.setdefault(
                        (definition.resource_type, via, target), (set(), set())
                    )
                    types.add(missing)
                    permissions.add(permission.name)
    return [
        _ArrowTargetWarning(
            f"{via}->{target} has no target on {', '.join(sorted(types))}; "
            f"used by permissions {', '.join(sorted(permissions))}.",
            obj=f"{resource_type}#{via}->{target}",
            hint="These subject types contribute nothing through this arrow (SpiceDB semantics).",
            id="rebac.W024",
        )
        for (resource_type, via, target), (types, permissions) in sorted(found.items())
    ]


@_register(
    ids=(
        "rebac.E009",
        "rebac.E010",
        "rebac.E011",
        "rebac.W009",
        "rebac.W016",
        "rebac.W020",
        "rebac.W021",
    )
)
def check_field_backed_relations(
    app_configs: Any = None,
    **kwargs: Any,
) -> list[checks.CheckMessage]:
    """Validate live relation backings and model-owned subject identity."""
    from ._id import subject_relation
    from .field_backing import (
        attribute_backing_model_errors,
        const_arrow_cycle_errors,
        const_backing_model_errors,
        const_target_definition_errors,
        field_backing_model_errors,
        lineage_arrow_errors,
        lineage_backing_model_errors,
        lineage_collation_errors,
        resolve_lineage_backing,
    )
    from .resources import model_resource_type

    issues: list[checks.CheckMessage] = []
    schema = _schema_for_checks()
    if schema is None:
        return issues

    def backing_errors(definition: Any, relation: Any) -> list[str]:
        return [
            *field_backing_model_errors(definition, relation),
            *attribute_backing_model_errors(definition, relation),
            *const_backing_model_errors(definition, relation),
            *lineage_backing_model_errors(definition, relation),
        ]

    unresolved = {
        (definition.resource_type, relation.name): errors
        for definition in schema.definitions
        for relation in definition.relations
        if (errors := backing_errors(definition, relation))
    }
    # A relation an earlier sync wrote, which the installed apps no longer
    # declare as it is stored, is the previous release's: sync replaces or
    # retires it. What the code declares in its place is checked instead.
    behind = _behind_the_code(schema, unresolved)
    for key, errors in unresolved.items():
        if key in behind:
            declared = behind[key]
            if declared is not None:
                errors = backing_errors(Definition(key[0], (declared,), ()), declared)
            else:
                errors = []
        issues.extend(checks.Error(error, id="rebac.E009") for error in errors)
    # Schema-level const checks (no Django model needed): a const arrow's target
    # type must resolve to a definition. Keep the public E010 const-arrow
    # restriction unchanged for compatibility and bounded proposed-object
    # preflight, even though positive data cycles terminate in stored reads.
    for error in const_target_definition_errors(schema):
        issues.append(checks.Error(error, id="rebac.E009"))
    for error in lineage_arrow_errors(schema):
        issues.append(checks.Error(error, id="rebac.E009"))
    for error in lineage_collation_errors(schema, kwargs.get("databases")):
        issues.append(checks.Error(error, id="rebac.E009"))
    for error in const_arrow_cycle_errors(schema):
        issues.append(checks.Error(error, id="rebac.E010"))
    issues.extend(_attribute_collation_warnings(schema))
    from django.db import connections, models, router

    from .schema.ast import LineageBinding

    for definition in schema.definitions:
        for relation in definition.relations:
            lineage = resolve_lineage_backing(definition, relation)
            if lineage is None:
                continue
            label = f"{definition.resource_type}#{relation.name}"
            for field in (lineage.parent, *lineage.scope):
                if not isinstance(field, models.ForeignKey) or field.remote_field.on_delete in (
                    models.CASCADE,
                    models.DB_CASCADE,
                    models.PROTECT,
                    models.RESTRICT,
                ):
                    continue
                issues.append(
                    checks.Warning(
                        f"{label}: {field.name} uses a delete handler that can change or leave lineage references.",
                        hint="Owned ORM value updates refuse inconsistent survivors. Database-side scope changes do not run lineage validation; review those handlers.",
                        id="rebac.W020",
                    )
                )
            if not isinstance(relation.backing, LineageBinding) or relation.backing.segment is None:
                continue
            fields = {lineage.path.name, *(field.name for field in lineage.scope)}
            nullable = any(field.null for field in lineage.scope)
            aliases = kwargs.get("databases") or [router.db_for_write(lineage.model)]
            unique = True
            for alias in aliases:
                if not router.allow_migrate_model(alias, lineage.model):
                    continue
                features = connections[alias].features
                covered = not nullable and any(
                    set(group) == fields for group in lineage.model._meta.unique_together
                )
                covered |= any(
                    isinstance(constraint, models.UniqueConstraint)
                    and set(constraint.fields) == fields
                    and constraint.condition in (None, ~models.Q(**{lineage.path.name: ""}))
                    and (constraint.condition is None or features.supports_partial_indexes)
                    and (
                        constraint.deferrable is None
                        or features.supports_deferrable_unique_constraints
                    )
                    and (
                        constraint.nulls_distinct is None
                        or features.supports_nulls_distinct_unique_constraints
                    )
                    and (not nullable or constraint.nulls_distinct is False)
                    for constraint in lineage.model._meta.constraints
                )
                unique &= covered
            if not unique:
                issues.append(
                    checks.Warning(
                        f"{label}: explicit segment has no effective scope/path uniqueness constraint.",
                        hint="Use trusted segment allocation and UniqueConstraint or unique_together on scope and path; nullable scopes require database-supported NULL-equal uniqueness.",
                        id="rebac.W021",
                    )
                )

    # RebacModelBase owns this metadata and Django's app registry owns the
    # concrete model inventory. Resolve the prefixed type through the same
    # public owner used by to_object_ref; do not maintain a second registry.
    from django.apps import apps

    declared_now: dict[tuple[str, str], Any] | None = None
    for model in apps.get_models():
        relation_name = subject_relation(model)
        if not relation_name:
            continue
        resource_type = model_resource_type(model)
        subject_definition = schema.get_definition(resource_type) if resource_type else None
        relation_names = (
            {relation.name for relation in subject_definition.relations}
            if subject_definition
            else set()
        )
        if relation_name not in relation_names:
            if declared_now is None:
                declared_now = (declared_relations() if _policy_is_stored() else None) or {}
            if resource_type and (resource_type, relation_name) in declared_now:
                # The code declares it and the stored policy does not hold it yet:
                # the sync will write it, so it is checked as the code declares it.
                declared = declared_now[resource_type, relation_name]
                if (resource_type, relation_name) not in behind:
                    issues.extend(
                        checks.Error(error, id="rebac.E009")
                        for error in backing_errors(
                            Definition(resource_type, (declared,), ()), declared
                        )
                    )
                behind[resource_type, relation_name] = declared
                continue
            issues.append(
                checks.Error(
                    f"{model._meta.label}: Meta.rebac_subject_relation "
                    f"{relation_name!r} is not a declared relation on "
                    f"{resource_type or '<unregistered>'}",
                    id="rebac.E011",
                )
            )
    if behind:
        names = sorted(f"{resource_type}#{name}" for resource_type, name in behind)
        shown = ", ".join(names[:8]) + (f" and {len(names) - 8} more" if len(names) > 8 else "")
        issues.append(
            checks.Warning(
                f"The stored policy is behind the installed apps in {len(names)} relation(s): "
                f"{shown}. An earlier sync wrote what is stored, and the apps no longer declare "
                "it so. Until the policy is synced, what is stored does not fit the models, "
                "and a read that reaches one of these relations raises SchemaError.",
                hint=(
                    "Run `manage.py rebac sync` (with --prune-stale to retire what no app "
                    "declares any more). The checks of these relations are made on what the "
                    "apps declare until then."
                ),
                id="rebac.W016",
            )
        )
    return issues


def _policy_is_stored() -> bool:
    """Whether the policy in force is the one stored in the database, which sync writes.

    A policy set in the process (``set_schema``) is no stored policy: no sync
    replaces it, and it is checked as it is.
    """
    from .backends import backend

    return not getattr(backend(), "_schema_is_manual", False)


def _behind_the_code(
    schema: Schema, unresolved: Mapping[tuple[str, str], Any]
) -> dict[tuple[str, str], Any]:
    """The stored relations of ``unresolved`` that predate the installed code.

    By resource type and name, each with the relation the apps declare in
    its place, or ``None`` where they declare none. A stored relation
    predates the code when a sync wrote it (a managed record names this very
    row, and the row still holds what that sync wrote) and the apps' sources
    no longer declare it as stored. A relation an administrator edited or
    created is not behind anything, one deleted and written again by hand
    included, nor is one the code declares as it is stored: these are
    checked as they are. Nothing is read when nothing is unresolved.
    """
    if not unresolved or not _policy_is_stored():
        return {}
    declared = declared_relations()
    if declared is None:
        return {}
    from django.contrib.contenttypes.models import ContentType

    from .management.commands.rebac import Command, _external_id
    from .models import PackageManagedRecord, SchemaRelation

    behind: dict[tuple[str, str], Any] = {}
    try:
        # A record names the row it was written for: one left behind by a
        # deleted row, or by another package, says nothing of this one.
        written_for: dict[tuple[str, int], set[str]] = {}
        for external_id, target_pk, content_hash in PackageManagedRecord.objects.filter(
            external_id__in=[_external_id("relation", *key) for key in unresolved],
            target_ct=ContentType.objects.get_for_model(SchemaRelation),
        ).values_list("external_id", "target_pk", "content_hash"):
            written_for.setdefault((external_id, target_pk), set()).add(content_hash)
        rows = SchemaRelation.objects.filter(
            definition__resource_type__in={resource_type for resource_type, _name in unresolved}
        ).select_related("definition")
        for row in rows:
            key = (row.definition.resource_type, row.name)
            if key not in unresolved:
                continue
            written = written_for.get((_external_id("relation", *key), row.pk), set())
            if written != {Command._row_hash(row)}:
                continue  # an administrator's row, or one two packages claim: as it is
            definition = schema.get_definition(key[0])
            stored = (
                next(
                    (found for found in definition.relations if found.name == key[1]),
                    None,
                )
                if definition is not None
                else None
            )
            if declared.get(key) != stored:
                behind[key] = declared.get(key)
    except (DatabaseError, RuntimeError) as exc:
        logging.getLogger("rebac.checks").debug("Managed records unavailable (%s)", exc)
        return {}
    return behind


@_register(ids=("rebac.E025",))
def check_identity_collations(app_configs: Any = None, **kwargs: Any) -> list[checks.CheckMessage]:
    """E025: owned MySQL identities need binary comparisons with NO PAD."""
    from django.db import connections, models
    from django.db.migrations.recorder import MigrationRecorder

    from ._identity_collation import binary_collation, padding_by_collation
    from .models import RebacResource, Relationship, RelationshipRegistry
    from .models.relationship import WIRE_VALUE_FIELDS

    if app_settings.REBAC_BACKEND != "local":
        return []  # E001 owns invalid backend selection.
    owned = {
        model: tuple(field for field in model._meta.local_fields if field.name in WIRE_VALUE_FIELDS)
        for model in (Relationship, RelationshipRegistry, RebacResource)
    }
    issues: list[checks.CheckMessage] = []
    for alias, migratable, present_models in _rebac_stores(owned, kwargs.get("databases")):
        connection = connections[alias]
        if connection.vendor != "mysql":
            continue
        models_here = {model: fields for model, fields in owned.items() if model in present_models}
        verification = f"Verify with manage.py check --database {alias}."
        try:
            if migratable:
                applied = MigrationRecorder(connection).applied_migrations()
                if ("rebac", "0014_mysql_identity_collations") not in applied:
                    logging.getLogger("rebac.checks").debug(
                        "%s: E025 deferred until REBAC migration 0014 is applied", alias
                    )
                    continue
                if ("rebac", "0015_mysql_caveat_name_collations") not in applied:
                    # Keep checking the six existing components during upgrades.
                    models_here = {
                        model: tuple(field for field in fields if field.name != "caveat_name")
                        for model, fields in models_here.items()
                    }
            tables = connection.introspection.table_names()
            present = {
                model: fields
                for model, fields in models_here.items()
                if model._meta.db_table in tables
            }
            if not present:
                continue
            observed = {}
            for model, fields in present.items():
                # Django's MySQL introspection omits inherited collations.
                # This aggregate asks for each column's actual collation even
                # on an empty table, without scanning any relationship rows.
                collations = (
                    model._base_manager.using(alias)
                    .filter(pk__isnull=True)
                    .aggregate(
                        **{
                            field.name: models.Func(
                                models.Max(field.name),
                                function="COLLATION",
                                output_field=models.CharField(),
                            )
                            for field in fields
                        }
                    )
                )
                observed[model] = collations
            actual_names = {actual for columns in observed.values() for actual in columns.values()}
            if any(not isinstance(actual, str) for actual in actual_names):
                raise DatabaseError("An identity column's collation could not be determined")
            padding = padding_by_collation(connection, actual_names)
            failing = {
                model: [
                    field
                    for field in fields
                    if not (
                        (
                            observed[model][field.name] == "binary"
                            or observed[model][field.name].endswith("_bin")
                        )
                        and padding[observed[model][field.name]] == "NO PAD"
                    )
                ]
                for model, fields in present.items()
            }
            # Only confirmed unsafe columns need repair. Finish inspection
            # before constructing any DDL, so check failures never suggest it.
            qn = connection.ops.quote_name
            collation = binary_collation(connection)
            statements = []
            for model, bad_fields in failing.items():
                if bad_fields:
                    clauses = ", ".join(
                        f"MODIFY {qn(cast(str, field.column))} {field.db_type(connection)} "
                        f"NOT NULL COLLATE {collation}"
                        for field in bad_fields
                    )
                    statements.append(f"ALTER TABLE {qn(model._meta.db_table)} {clauses};")
            migration = (
                "0015"
                if any(
                    field.name == "caveat_name" for fields in failing.values() for field in fields
                )
                else "0014"
            )
            hint = (
                f"{migration} is already recorded; restore the columns: "
                if migratable
                else "Migrations cannot reach this alias; apply where its schema is managed: "
            )
            hint += " ".join(statements)
            hint += f" These statements copy each affected table and block writes. {verification}"
            alias_issues = [
                checks.Error(
                    f"{alias}: {model._meta.db_table}.{field.name} uses collation "
                    f"{observed[model][field.name]!r} ({padding[observed[model][field.name]]}); "
                    "wire identities require NO PAD binary comparisons.",
                    hint=hint,
                    id="rebac.E025",
                )
                for model, bad_fields in failing.items()
                for field in bad_fields
            ]
        except DatabaseError as exc:
            issues.append(
                checks.Error(
                    f"{alias}: identity collations could not be checked: {exc}",
                    hint=f"Resolve the database inspection error, then retry. {verification}",
                    id="rebac.E025",
                )
            )
        else:
            issues.extend(alias_issues)
    return issues


def _attribute_collation_warnings(schema: Any) -> list[checks.CheckMessage]:
    """W009 — text attribute containers need a deterministic, case-sensitive collation.

    The lazy queryset scope compares a text attribute column in SQL (which
    follows the column collation) while direct checks and ``accessible()``
    compare Python strings exactly. Best-effort detection only: an explicit
    ``db_collation`` ending in ``_ci``, or no explicit collation on MySQL,
    whose defaults are case-insensitive. Other databases and collations are
    left to the documented rule.
    """
    from django.db import DEFAULT_DB_ALIAS, connections, models

    from .field_backing import resolve_attribute_backing

    vendor = connections[DEFAULT_DB_ALIAS].vendor
    issues: list[checks.CheckMessage] = []
    for definition in schema.definitions:
        for relation in definition.relations:
            backing = resolve_attribute_backing(definition, relation)
            if backing is None or not isinstance(
                backing.field, (models.CharField, models.TextField)
            ):
                continue
            collation: str | None = getattr(backing.field, "db_collation", None)
            if collation is None and vendor != "mysql":
                continue
            if collation is not None and not collation.lower().endswith("_ci"):
                continue
            column = f"{backing.target_model._meta.label}.{backing.field.name}"
            issues.append(
                checks.Warning(
                    f"{definition.resource_type}#{relation.name}: attribute column {column} "
                    f"uses collation {collation or 'the MySQL default'}, which is "
                    "case-insensitive; SQL scoping and Python checks would disagree on "
                    "container ids that differ only by case.",
                    hint="Give the column a deterministic, case-sensitive db_collation.",
                    id="rebac.W009",
                )
            )
    return issues


@_register(ids=("rebac.W001",))
def check_auth_backend_installed(
    app_configs: Any = None, **kwargs: Any
) -> list[checks.CheckMessage]:
    """Warn if `rebac.backends.auth.RebacBackend` is not in AUTHENTICATION_BACKENDS."""
    from django.conf import settings
    from django.utils.module_loading import import_string

    from .backends.auth import RebacBackend

    backends = getattr(settings, "AUTHENTICATION_BACKENDS", [])
    found = False
    for path in backends:
        try:
            cls = import_string(path)
        except ImportError, AttributeError, TypeError:
            continue
        if isinstance(cls, type) and issubclass(cls, RebacBackend):
            found = True
            break
    if not found:
        return [
            checks.Warning(
                "rebac.backends.auth.RebacBackend not in AUTHENTICATION_BACKENDS. "
                "Per-object `user.has_perm(perm, obj)` checks will not route through REBAC.",
                id="rebac.W001",
                hint=(
                    'Add "rebac.backends.auth.RebacBackend" to '
                    "AUTHENTICATION_BACKENDS, before django.contrib.auth.backends.ModelBackend."
                ),
            )
        ]
    return []


@_register(ids=("rebac.E007", "rebac.W006"))
def check_zookie_transport_setting(
    app_configs: Any = None, **kwargs: Any
) -> list[checks.CheckMessage]:
    """E007 + W006 — validate ``REBAC_ZOOKIE_TRANSPORT`` configuration.

    E007 — value must be one of ``"none" / "header" / "session"``.
    W006 — ``"session"`` requires ``django.contrib.sessions`` in
           ``INSTALLED_APPS``; otherwise request handling raises at
           the session-key access in :meth:`ActorMiddleware._rehydrate_zookie`.
    """
    from django.conf import settings

    transport = app_settings.REBAC_ZOOKIE_TRANSPORT
    issues: list[checks.CheckMessage] = []
    if transport not in ("none", "header", "session"):
        issues.append(
            checks.Error(
                f"REBAC_ZOOKIE_TRANSPORT={transport!r} (expected 'none', 'header', or 'session')",
                id="rebac.E007",
            )
        )
        return issues
    if transport == "session" and "django.contrib.sessions" not in getattr(
        settings, "INSTALLED_APPS", []
    ):
        issues.append(
            checks.Warning(
                "REBAC_ZOOKIE_TRANSPORT='session' but "
                "'django.contrib.sessions' is not in INSTALLED_APPS. "
                "The middleware will skip Zookie persistence; reads "
                "won't get the post-write freshness upgrade.",
                hint=(
                    "Add 'django.contrib.sessions' to INSTALLED_APPS, "
                    "or switch to REBAC_ZOOKIE_TRANSPORT='header' / 'none'."
                ),
                id="rebac.W006",
            )
        )
    return issues


@_register(ids=("rebac.E003", "rebac.E004"))
def check_actor_middleware_order(
    app_configs: Any = None, **kwargs: Any
) -> list[checks.CheckMessage]:
    """Ensure ActorMiddleware appears after the configured auth middleware."""
    from django.conf import settings

    middleware = list(getattr(settings, "MIDDLEWARE", []))
    actor_path = "rebac.middleware.ActorMiddleware"
    auth_path = app_settings.REBAC_AUTHENTICATION_MIDDLEWARE
    if actor_path not in middleware:
        return []
    if auth_path not in middleware:
        return [
            checks.Error(
                f"{actor_path} requires {auth_path} in MIDDLEWARE.",
                id="rebac.E003",
            )
        ]
    if middleware.index(actor_path) < middleware.index(auth_path):
        return [
            checks.Error(
                f"{actor_path} must appear after {auth_path} in MIDDLEWARE.",
                id="rebac.E004",
            )
        ]
    return []


def _is_rebac_bound(model: Any) -> bool:
    """A model is RBAC-bound iff its ``_meta`` carries a truthy
    ``rebac_resource_type`` attribute (set by ``RebacModelBase`` from
    ``Meta.rebac_resource_type``)."""
    meta = getattr(model, "_meta", None)
    if meta is None:
        return False
    return bool(getattr(meta, "rebac_resource_type", None))


@_register(ids=("rebac.E005", "rebac.W004"))
def check_universal_admin_in_roles(
    app_configs: Any = None, **kwargs: Any
) -> list[checks.CheckMessage]:
    """Warn when a ``<namespace>/role`` definition is missing the universal-admin
    role's ``#member`` subject in its ``member`` relation type union.

    The expected pattern (per the ``rebac.roles`` convention) is::

        definition storage/role {
            relation member: auth/user
                           | auth/group#member
                           | platform/role:admin#member       // universal admin
        }

    Membership flows through explicit linking tuples from each role object
    to ``platform/role:admin#member``; allowed-subject entries alone grant nothing.

    The role checked is configurable via ``REBAC_UNIVERSAL_ADMIN_ROLE``
    (default ``None``). Set an application-owned role reference to enable it.

    Only fires when the schema has been loaded from the DB (post-``rebac
    sync``); a fresh install with no rows produces no warnings.
    """
    universal = app_settings.REBAC_UNIVERSAL_ADMIN_ROLE
    if not universal:
        return []
    if ":" not in universal:
        return [
            checks.Error(
                f"REBAC_UNIVERSAL_ADMIN_ROLE={universal!r} is not a valid "
                f"<namespace>/role:<name> spec",
                id="rebac.E005",
            )
        ]
    expected_type, expected_id = universal.split(":", 1)

    schema = _schema_for_checks()
    if schema is None:
        return []

    issues: list[checks.CheckMessage] = []
    for definition in schema.definitions:
        # Only role definitions — by convention these live under
        # ``<namespace>/role`` resource types.
        if not is_role_type(definition.resource_type):
            continue
        # The universal-admin role itself is exempt (it would otherwise
        # reference itself, creating a self-loop with no semantic).
        if definition.resource_type == expected_type:
            continue
        member_relation = next(
            (r for r in definition.relations if r.name == "member"),
            None,
        )
        if member_relation is None:
            continue  # role definition without a member relation — handled by other lint
        has_universal = any(
            sub.type == expected_type and sub.id == expected_id and sub.relation == "member"
            for sub in member_relation.allowed_subjects
        )
        if not has_universal:
            issues.append(
                checks.Warning(
                    f"Role definition {definition.resource_type!r} is missing "
                    f"the universal-admin entry ({universal}#member) from its "
                    f"member relation type union. Grants of {universal} will not "
                    f"flow through to this role.",
                    hint=(
                        f"Add `| {universal}#member` to the `member` relation's "
                        f"type union in {definition.resource_type}'s rebac.zed "
                        f"definition. Or set REBAC_UNIVERSAL_ADMIN_ROLE = None "
                        f"to disable this check globally."
                    ),
                    id="rebac.W004",
                )
            )
    return issues


@_register(ids=("rebac.W003",))
def check_cross_rbac_relations(app_configs: Any = None, **kwargs: Any) -> list[checks.CheckMessage]:
    """Warn when an RBAC-bound model declares a forward FK / O2O / M2M whose
    target is also RBAC-bound.

    Bare-string ``qs.prefetch_related("rel")`` against an RBAC-bound related
    model does not auto-scope in v1 — callers must use the explicit
    ``Prefetch(queryset=Related.objects.with_actor(actor))`` form. This check
    surfaces every such relation at startup so the JOIN-leak surface is
    greppable. Reverse accessors are out of scope for v1.

    Off by default because the warning fires for the *existence* of the
    relation, not for any actual bare-string usage — on a healthy
    codebase that already wraps prefetches in
    ``Prefetch(queryset=...with_actor(actor))`` the check is pure noise
    and drowns real warnings. Opt in by setting
    ``REBAC_LINT_BARE_PREFETCH = True`` when you want the one-off audit.
    """
    if not app_settings.REBAC_LINT_BARE_PREFETCH:
        return []

    from django.apps import apps
    from django.db import models

    issues: list[checks.CheckMessage] = []
    relation_types = (models.ForeignKey, models.OneToOneField, models.ManyToManyField)
    for model in apps.get_models():
        if not _is_rebac_bound(model):
            continue
        for field in model._meta.get_fields():
            # Limit to forward declarations: skip reverse accessors and
            # auto-created intermediates.
            if not isinstance(field, relation_types):
                continue
            related = getattr(field, "related_model", None)
            if related is None:
                continue
            if not _is_rebac_bound(related):
                continue
            model_label = f"{model._meta.app_label}.{model.__name__}"
            related_label = f"{related._meta.app_label}.{related.__name__}"
            issues.append(
                checks.Warning(
                    f"{model_label}.{field.name}: bare-string "
                    "select_related/prefetch_related against RBAC-bound "
                    f"related model {related_label} won't auto-scope.",
                    hint=(
                        f'Use queryset.rebac_select_related("{field.name}") for '
                        "to-one joins or "
                        f'queryset.rebac_prefetch_related("{field.name}") for '
                        "prefetches."
                    ),
                    obj=model,
                    id="rebac.W003",
                )
            )
    return issues


@_register(checks.Tags.models, ids=("rebac.E033",))
def check_relation_descriptors(app_configs: Any = None, **kwargs: Any) -> list[checks.CheckMessage]:
    """A later AppConfig must not replace a prepared native relation read gate."""
    from django.apps import apps

    from .relation_loading import _RelatedFieldReads, relation_descriptors

    models = (
        (model for config in app_configs for model in config.get_models(include_auto_created=True))
        if app_configs is not None
        else apps.get_models(include_auto_created=True)
    )
    missing = {}
    for model in models:
        for owner, name, descriptor in relation_descriptors(model):
            if not isinstance(descriptor, _RelatedFieldReads):
                label = f"{owner._meta.label}.{name}"
                missing[label] = checks.Error(
                    f"{label}: the prepared native relation descriptor was replaced or is missing.",
                    hint="Keep the descriptor prepared by rebac; install consumer descriptor subclasses before model preparation.",
                    obj=owner,
                    id="rebac.E033",
                )
    return [missing[label] for label in sorted(missing)]


@_register(ids=("rebac.E018",))
def check_tracked_models_setting(
    app_configs: Any = None, **kwargs: Any
) -> list[checks.CheckMessage]:
    from django.apps import apps

    wrong = app_settings.problem("REBAC_TRACKED_MODELS")
    if wrong is not None:
        return [
            checks.Error(
                f"REBAC_TRACKED_MODELS must be a list or tuple of app_label.ModelName strings; "
                f"{wrong.problem()}: {wrong.reading()}. A process cannot start with it: "
                "django.setup() raises while it imports the models, before any check runs.",
                hint=(
                    'A one-label tuple needs its comma: ("app_label.Model",). Without it the '
                    "value is a str."
                ),
                id="rebac.E018",
            )
        ]
    labels = app_settings.REBAC_TRACKED_MODELS
    issues: list[checks.CheckMessage] = []
    for label in sorted(set(labels)):
        try:
            model = apps.get_model(label)
        except LookupError, ValueError:
            model = None
        if model is None or model._meta.abstract:
            issues.append(
                checks.Error(f"REBAC_TRACKED_MODELS: unknown model {label!r}.", id="rebac.E018")
            )
    return issues


@_register(ids=("rebac.E023",))
def check_declared_base_managers(
    app_configs: Any = None, **kwargs: Any
) -> list[checks.CheckMessage]:
    """E023: a declared base manager must return every row through a TrackedQuerySet."""
    from django.apps import apps

    from .managers import RebacQuerySet, TrackedQuerySet
    from .mixins import INJECTED_BASE_MANAGER, RebacTrackedMixin

    configs = apps.get_app_configs() if app_configs is None else app_configs
    issues: list[checks.CheckMessage] = []
    for config in configs:
        for model in config.get_models():
            if not issubclass(model, RebacTrackedMixin):
                continue
            name = model._meta.base_manager_name
            if name == INJECTED_BASE_MANAGER:
                continue
            rows = model._base_manager.all()
            if isinstance(rows, RebacQuerySet) or not isinstance(rows, TrackedQuerySet):
                problem = f"returns {type(rows).__name__}, which is not a rebac.TrackedQuerySet"
            elif rows.query.where or rows.query.is_sliced:
                problem = "filters rows"
            else:
                continue
            issues.append(
                checks.Error(
                    f"{model._meta.label}: the declared base manager {name!r} {problem}.",
                    hint=(
                        "The library reads a model's source rows and gates writes to them "
                        "through its base manager. Return an unfiltered, unscoped "
                        "TrackedQuerySet from get_queryset()."
                    ),
                    obj=model,
                    id="rebac.E023",
                )
            )
    return issues


@_register(ids=("rebac.E024",))
def check_default_managers(app_configs: Any = None, **kwargs: Any) -> list[checks.CheckMessage]:
    """E024: a RebacMixin model's default manager must return a RebacQuerySet."""
    from django.apps import apps

    from .managers import RebacQuerySet
    from .mixins import RebacMixin
    from .resources import model_resource_type

    configs = apps.get_app_configs() if app_configs is None else app_configs
    issues: list[checks.CheckMessage] = []
    for config in configs:
        for model in config.get_models():
            # A RebacMixin model without a resource type has no row policy
            # to scope (a helper table); its manager is its own business.
            if not issubclass(model, RebacMixin) or not model_resource_type(model):
                continue
            rows = model._default_manager.all()
            if isinstance(rows, RebacQuerySet):
                continue
            issues.append(
                checks.Error(
                    f"{model._meta.label}: the default manager "
                    f"{model._meta.default_manager_name!r} returns {type(rows).__name__}, "
                    "which is not a rebac.RebacQuerySet.",
                    hint=(
                        "Django's admin, model forms, related managers and validate_unique() "
                        "read a model's rows through its default manager. Derive it from "
                        "RebacManager (RebacManager.from_queryset(...)) so those reads are "
                        "actor-scoped, or drop RebacMixin from a model that needs no scope."
                    ),
                    obj=model,
                    id="rebac.E024",
                )
            )
    return issues


@_register(ids=("rebac.W010",))
def check_stale_override_references(
    app_configs: Any = None, **kwargs: Any
) -> list[checks.CheckMessage]:
    """W010: an active override has a missing target row or local expression name."""
    from django.db import DEFAULT_DB_ALIAS

    from .backends import backend
    from .composition import stored_stale_overrides

    if _repairing_schema.get():
        return []  # Sync reports new strandings and a summary itself.
    try:
        active = backend()
    except ValueError:
        # E001 reports an invalid backend setting; this check needs a backend.
        return []
    if active._schema_is_manual:
        return []
    try:
        stale = stored_stale_overrides(DEFAULT_DB_ALIAS)
    except DatabaseError, RuntimeError, SchemaError:
        return []
    return [
        checks.Warning(
            f"Stored override {row.pk} has a missing target row or local expression name; ignored.",
            id="rebac.W010",
            hint="Update or delete the stale SchemaOverride row.",
        )
        for row in stale
    ]


@_register(checks.Tags.urls, ids=("rebac.W018",))
def check_drf_actor_boundaries(app_configs: Any = None, **kwargs: Any) -> list[checks.CheckMessage]:
    """List DRF URLs whose declared permissions leave their actor anonymous."""
    from importlib.util import find_spec

    from django.conf import settings
    from django.urls import URLResolver, get_resolver

    if (
        not app_settings.REBAC_ENABLED
        or find_spec("rest_framework") is None
        or not getattr(settings, "ROOT_URLCONF", None)
    ):
        return []
    from rest_framework.permissions import AND, OR, OperandHolder
    from rest_framework.routers import APIRootView

    from ._view_boundary import drf_view_class, view_boundary
    from .drf import RebacIdentity

    issues: list[checks.CheckMessage] = []
    seen: set[int] = set()

    def installs_identity(permission: Any) -> bool:
        if isinstance(permission, type):
            return issubclass(permission, RebacIdentity)
        if isinstance(permission, OperandHolder):
            left = installs_identity(permission.op1_class)
            right = installs_identity(permission.op2_class)
            if permission.operator_class is AND:
                return left or right
            if permission.operator_class is OR:
                return left and right
        return False

    def visit(patterns: Any, prefix: str = "") -> None:
        for pattern in patterns:
            route = prefix + str(pattern.pattern)
            if isinstance(pattern, URLResolver):
                visit(pattern.url_patterns, route)
                continue
            if id(pattern.callback) in seen:
                continue
            seen.add(id(pattern.callback))
            callback = view_boundary(pattern.callback)
            cls = drf_view_class(callback)
            if cls is None or cls is APIRootView:
                continue
            view: Any = cls
            permissions: Any = getattr(callback, "initkwargs", {}).get(
                "permission_classes", view.permission_classes
            )
            if not any(installs_identity(p) for p in permissions):
                issues.append(
                    checks.Warning(
                        f"DRF URL {route!r} ({cls.__name__}) has no REBAC identity permission; "
                        "its actor remains anonymous.",
                        obj=pattern,
                        hint="Add RebacIdentity or RebacPermission to permission_classes "
                        "or REST_FRAMEWORK DEFAULT_PERMISSION_CLASSES.",
                        id="rebac.W018",
                    )
                )

    visit(get_resolver().url_patterns)
    return issues


@_register(ids=("rebac.E030",))
def check_audit_routing(app_configs: Any = None, **kwargs: Any) -> list[checks.CheckMessage]:
    """Transactional audits must follow their router on the owner's connection."""
    from django.db import router

    from .audit import audit_enabled
    from .models import (
        PermissionAuditEvent,
        SchemaDefinition,
        SchemaOverride,
        active_relationship_model,
    )

    if not audit_enabled():
        return []
    alias = router.db_for_write(PermissionAuditEvent)
    owners = (active_relationship_model(), SchemaDefinition, SchemaOverride)
    issues: list[checks.CheckMessage] = []
    for model in owners:
        owner_alias = router.db_for_write(model)
        if owner_alias != alias or not router.allow_migrate_model(
            owner_alias, PermissionAuditEvent
        ):
            issues.append(
                checks.Error(
                    f"{model._meta.label} writes to {owner_alias!r}, but PermissionAuditEvent "
                    f"must route and migrate there (its write alias is {alias!r}).",
                    hint="Co-locate transactional audit writes with their owners.",
                    obj=model,
                    id="rebac.E030",
                )
            )
    return issues


@_register(ids=("rebac.W019",))
def check_audit_switches(app_configs: Any = None, **kwargs: Any) -> list[checks.CheckMessage]:
    """Name each opt-in switch suppressed by the master audit switch."""
    from .audit import audit_enabled

    if audit_enabled():
        return []
    return [
        checks.Warning(
            f"{name} is read as True but has no effect while REBAC_AUDIT_ENABLED=False.",
            hint="Enable REBAC_AUDIT_ENABLED to record these rows, or turn this switch off.",
            obj=name,
            id="rebac.W019",
        )
        for name in ("REBAC_AUDIT_BYPASSES", "REBAC_AUDIT_DENIALS")
        if getattr(app_settings, name)
    ]
