"""Single management command with subcommands.

python manage.py rebac sync                     # idempotent; applies changed declarations
python manage.py rebac sync --check             # CI gate; non-zero on drift
python manage.py rebac sync --force-overwrite   # destructive; overwrites admin edits
python manage.py rebac sync --prune-stale --yes # retire removed package policy
python manage.py rebac check                    # validate without writes
python manage.py rebac build-zed                # emit effective.zed
python manage.py rebac scope-sizes --reader auth/user:42 --lift-limits --output sizes.jsonl
python manage.py rebac explain <type>.<perm>    # print compiled expression
python manage.py rebac sweep --reader auth/user:42 --candidate REBAC_ROW_SCOPE=true --output sweep.json
python manage.py rebac migrate-storage --to denormalized   # recommended storage cutover
python manage.py rebac grant storage/role:viewer auth/user:42
python manage.py rebac revoke storage/role:viewer auth/user:42
python manage.py rebac relationships --resource storage/role:viewer
python manage.py rebac unset-ids                # rows and principals whose id is unset
"""

from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import Iterable
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from django.apps import apps
from django.core.exceptions import FieldDoesNotExist
from django.core.management.base import BaseCommand, CommandError
from django.db import connections, models, router
from django.db.models import Model, Q
from django.utils import timezone

from ...conf import app_settings
from ...errors import SchemaError
from ...models.resource import RebacResource
from ...schema import Schema, render_zed
from ...schema.ast import backing_to_dict
from ...schema.sources import InstalledSources, SchemaSource, SourceRefusal
from ...types import ObjectRef, SubjectRef

if TYPE_CHECKING:
    from ...models.relationship import RelationshipQuerySet, RelationshipRegistryQuerySet


def _container_ref(value: str) -> ObjectRef:
    from ...roles import _parse_role, is_role_type

    ref = _parse_role(value) if is_role_type(value.partition(":")[0]) else ObjectRef.parse(value)
    if not ref.resource_type or not ref.resource_id or "#" in value:
        raise ValueError(f"Invalid ObjectRef: {value!r} (expected '<type>:<id>')")
    return ref


def _subject_ref(value: str) -> SubjectRef:
    ref = SubjectRef.parse(value)
    if (
        not ref.subject_type
        or not ref.subject_id
        or ("#" in value and not ref.optional_relation)
        or "#" in ref.optional_relation
    ):
        raise ValueError(f"Invalid SubjectRef: {value!r} (expected '<type>:<id>[#relation]')")
    return ref


# The stored ids an unset id leaves: empty, and the text earlier versions wrote for ``None``.
_UNSET_IDS = ("", "None")

# Where the operator removes what the finder lists.
_REMOVE_EXACTLY = (
    "Remove a listed row by its exact stored values with "
    'rebac.relationships.delete_relationship(RelationshipTuple(...)), "" and "None" included. '
    "Never with delete_relationships(RelationshipFilter(...)) and an empty field: an empty "
    'filter field matches every value, so RelationshipFilter(subject_id="") deletes every row '
    "the other fields select."
)

# ``unset-ids --check``: something listed, or nothing listed and something not examined.
_LISTED, _NOT_EXAMINED = 1, 3
# ``unset-ids``, whatever the options: the relationship table is not there (migrations not run).
_NO_TABLE = 4


def _principal_models() -> list[tuple[str, type[Model], str | None]]:
    """The models ``to_subject_ref()`` resolves by an id attribute.

    With each, the attribute a ``@rebac_subject`` registration names, or ``None`` for the
    user model and Group, whose attribute ``subject_id_attr()`` decides from the settings.
    Reads no setting: the caller decides the attribute where it reports a setting it cannot
    read.
    """
    from django.contrib.auth import get_user_model
    from django.contrib.auth.models import Group

    from ...actors import _subject_registry

    found: dict[type[Model], str | None] = {get_user_model(): None, Group: None}
    for cls, (_type, id_attr) in _subject_registry.items():
        if isinstance(cls, type) and issubclass(cls, Model) and not cls._meta.abstract:
            found.setdefault(cls, id_attr)
    return sorted(
        ((model._meta.label, model, attr) for model, attr in found.items()),
        key=lambda entry: entry[0],
    )


def _missing_tables(model: type[Model]) -> list[str]:
    """The tables ``model`` reads that its database does not have, in the order it reads them."""
    from ...models import RelationshipRegistry

    alias = router.db_for_read(model)
    tables = [model._meta.db_table]
    if model is RelationshipRegistry:
        tables.append(RebacResource._meta.db_table)
    present = set(connections[alias].introspection.table_names())
    return [table for table in tables if table not in present]


def _stored_field(model: type[Model], attr: str) -> models.Field[Any, Any] | None:
    """The concrete field an id attribute reads, or ``None`` for a property or a path."""
    if attr == "pk":
        return model._meta.pk
    try:
        field = model._meta.get_field(attr)
    except FieldDoesNotExist:
        return None
    return field if isinstance(field, models.Field) and field.concrete else None


def _require_known_types(*resource_types: str) -> None:
    from ...backends import backend

    schema = backend().schema()
    for resource_type in resource_types:
        if schema.get_definition(resource_type) is None:
            raise ValueError(f"unknown resource type: {resource_type}")


def _stale_record_prune_order(external_id: str) -> tuple[int, str]:
    kind, _, _name = external_id.partition(":")
    order = {
        "relation": 0,
        "permission": 0,
        "definition": 1,
        "caveat": 1,
    }
    return (order.get(kind, 2), external_id)


def _external_id(kind: str, resource_type: str, name: str | None = None) -> str:
    """The managed-record id of one schema fragment: ``kind:type`` or ``kind:type#name``."""
    return f"{kind}:{resource_type}" if name is None else f"{kind}:{resource_type}#{name}"


def _schema_external_ids(schema: Schema) -> set[str]:
    """Identify the package-owned fragments of one parsed source."""
    return {
        *(_external_id("caveat", caveat.name) for caveat in schema.caveats),
        *(
            _external_id("definition", definition.resource_type)
            for definition in schema.definitions
        ),
        *(
            _external_id("relation", definition.resource_type, relation.name)
            for definition in schema.definitions
            for relation in definition.relations
        ),
        *(
            _external_id("permission", definition.resource_type, permission.name)
            for definition in schema.definitions
            for permission in definition.permissions
        ),
    }


def _worded(refusal: SourceRefusal) -> tuple[list[str], str]:
    """One refusal of the sources as ``sync`` and ``check`` word it.

    The errors behind it, one to a line, and its summary. ``sync`` writes the
    errors and raises the summary (for a source that does not parse, what the
    parser raised); ``check`` writes the errors, or the summary of a refusal
    that has none.
    """
    if refusal.kind == "unparsable":
        return [], f"{refusal.package}: {refusal.cause}"
    if refusal.kind == "invalid":
        return (
            [f"  {refusal.package}: {error}" for error in refusal.errors],
            f"Schema validation failed for {refusal.package}",
        )
    if refusal.kind == "duplicate":
        return [], f"Duplicate {refusal.name} found in {refusal.previous} and {refusal.package}"
    return (
        [f"  effective schema: {error}" for error in refusal.errors],
        "Effective schema validation failed",
    )


def _spelled(value: Any) -> Any:
    """A natural-key value as sync compares it: a definition by its resource type, not its PK."""
    return str(value) if isinstance(value, Model) else value


def _natural(natural_key: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(_spelled(value) for value in natural_key.values())


def _keyed(rows: Iterable[Any], fields: Iterable[str]) -> dict[tuple[Any, ...], Any]:
    """``rows`` by their natural key over ``fields``."""
    return {_natural({field: getattr(row, field) for field in fields}): row for row in rows}


class _SyncBatch:
    """One package's schema rows and managed records, read once and written in bulk.

    ``row`` answers from the rows the package's source names, read when the
    batch is built, and from the rows it will create. ``flush`` creates the
    pending rows parents first, updates the changed rows and then writes the
    managed records, each naming its row's key.
    """

    RECORD_FIELDS = (
        "schema_revision",
        "target_ct",
        "target_pk",
        "content_hash",
        "no_update",
        "last_synced_at",
    )

    def __init__(self, schema: Schema, *, package: str, using: str) -> None:
        from ...models import (
            PackageManagedRecord,
            SchemaCaveat,
            SchemaDefinition,
            SchemaPermission,
            SchemaRelation,
        )

        self.package, self.using, self.now = package, using, timezone.now()
        definitions = list(
            SchemaDefinition.objects.using(using).filter(
                resource_type__in=[d.resource_type for d in schema.definitions]
            )
        )
        caveats = SchemaCaveat.objects.using(using).filter(
            name__in=[c.name for c in schema.caveats]
        )
        # Parents first: ``flush`` creates in this order.
        self.rows: dict[Any, dict[tuple[Any, ...], Any]] = {
            SchemaCaveat: _keyed(caveats, ("name",)),
            SchemaDefinition: _keyed(definitions, ("resource_type",)),
        }
        for model_cls in (SchemaRelation, SchemaPermission):
            children = model_cls.objects.using(using).filter(definition__in=definitions)
            self.rows[model_cls] = _keyed(
                children.select_related("definition"), ("definition", "name")
            )
        self.records = {
            record.external_id: record
            for record in PackageManagedRecord.objects.using(using).filter(package=package)
        }
        self.declared: set[tuple[Any, tuple[Any, ...]]] = set()
        self.created: dict[Any, list[tuple[Any, dict[str, Any]]]] = {
            model: [] for model in self.rows
        }
        self.updated: dict[Any, tuple[list[str], list[Any]]] = {}
        self.claims: list[tuple[Any, str, str]] = []
        self.refreshed: list[Any] = []
        self.kept: list[Any] = []  # Declared rows sync keeps: admin edits it does not overwrite.

    def row(self, model_cls: Any, natural_key: dict[str, Any]) -> Any:
        """The row the source declares under ``natural_key``, read or pending; ``None`` if absent."""
        key = _natural(natural_key)
        self.declared.add((model_cls, key))
        return self.rows[model_cls].get(key)

    def stale(self, model_cls: Any) -> list[Any]:
        """The read rows of ``model_cls`` the source no longer declares."""
        return [
            row
            for key, row in self.rows[model_cls].items()
            if (model_cls, key) not in self.declared
        ]

    def create(self, model_cls: Any, natural_key: dict[str, Any], payload: dict[str, Any]) -> Any:
        row = self.rows[model_cls][_natural(natural_key)] = model_cls(**natural_key, **payload)
        row._state.db = self.using  # Rows related to it route to its alias, as to a saved row's.
        self.created[model_cls].append((row, natural_key))
        return row

    def update(self, row: Any, payload: dict[str, Any]) -> None:
        for key, value in payload.items():
            setattr(row, key, value)
        if payload:
            self.updated.setdefault(type(row), (list(payload), []))[1].append(row)

    def claim(self, row: Any, external_id: str, content_hash: str) -> None:
        """Record ``row`` as the package's, in its managed record (reused when present)."""
        self.claims.append((row, external_id, content_hash))

    def refresh(self, record: Any, content_hash: str) -> None:
        record.content_hash, record.last_synced_at = content_hash, self.now
        self.refreshed.append(record)

    def flush(self) -> None:
        from django.contrib.contenttypes.models import ContentType

        from ...models import PackageManagedRecord

        for model_cls, created in self.created.items():
            if not created:
                continue
            rows = model_cls.objects.using(self.using)
            rows.bulk_create([row for row, _ in created])
            if missing := {_natural(key): row for row, key in created if row.pk is None}:
                # A backend that returns no inserted keys (MySQL): one read per table.
                fields = list(created[0][1])
                lookups = {f"{field}__in": {key[field] for _, key in created} for field in fields}
                found = rows.filter(**lookups)
                if "definition" in fields:  # Spelled by its resource type, as when read.
                    found = found.select_related("definition")
                for key, row in _keyed(found, fields).items():
                    if key in missing:
                        missing[key].pk = row.pk
        for model_cls, (fields, rows) in self.updated.items():
            model_cls.objects.using(self.using).bulk_update(rows, fields)
        new = []
        for row, external_id, content_hash in self.claims:
            record = self.records.get(external_id)
            if record is None:
                record = PackageManagedRecord(package=self.package, external_id=external_id)
                new.append(record)
            else:
                self.refreshed.append(record)
            record.schema_revision, record.no_update, record.target_pk = 1, True, row.pk
            record.target_ct = ContentType.objects.db_manager(self.using).get_for_model(type(row))
            record.content_hash, record.last_synced_at = content_hash, self.now
        records = PackageManagedRecord.objects.using(self.using)
        records.bulk_create(new)
        if self.refreshed:
            records.bulk_update(self.refreshed, self.RECORD_FIELDS)


class Command(BaseCommand):
    help = "Manage rebac schema and relationships."

    def add_arguments(self, parser: Any) -> None:
        sub = parser.add_subparsers(dest="cmd", required=True)

        p_sync = sub.add_parser("sync", help="Load permissions.zed files into Schema* tables")
        p_sync.add_argument(
            "--check",
            action="store_true",
            help="CI gate: apply and roll back to detect drift/refusals; needs a writable primary.",
        )
        p_sync.add_argument(
            "--force-overwrite",
            action="store_true",
            help="Overwrite admin-edited rows and delete every stale row; destructive.",
        )
        p_sync.add_argument(
            "--prune-stale",
            action="store_true",
            help="Retire stale package-owned policy without overwriting live edits.",
        )
        p_sync.add_argument("--package", help="Limit to one package")
        p_sync.add_argument(
            "--allow-stale-overrides",
            action="store_true",
            help="Confirm new tighten/disable/recaveat strandings caused by this sync.",
        )
        p_sync.add_argument("--yes", action="store_true", help="Skip confirmation")
        p_sync.add_argument("--database", default=None, choices=tuple(connections))

        sub.add_parser("check", help="Validate without writing.")

        p_build = sub.add_parser("build-zed", help="Emit unified effective.zed")
        p_build.add_argument("--out", default=None)

        p_explain = sub.add_parser("explain", help="Print compiled expression for <type>.<perm>")
        p_explain.add_argument("target", help="e.g. blog/post.read")

        sizes = sub.add_parser(
            "scope-sizes", help="Measure paired reads on a stationary database copy."
        )
        sizes.add_argument("--model", action="append", metavar="app.Model")
        sizes.add_argument("--reader", action="append", required=True, metavar="TYPE:ID[#relation]")
        sizes.add_argument("--output", required=True, help="Write the paired JSON lines here.")
        sizes.add_argument(
            "--lift-limits", action="store_true", help="Also measure past today's size limits."
        )
        sizes.add_argument("--i-know-this-resets-kept-statements", action="store_true")

        p_sweep = sub.add_parser(
            "sweep",
            help="Compare cold, warm and interleaved reads on a fixed test fixture.",
            description=(
                "Both sides require REBAC_ENABLED=True. If the candidate and current settings "
                "resolve to identical values, the sweep refuses to run and shows the requested "
                "and resolved values for each setting. 'default' means no override was supplied."
            ),
        )
        p_sweep.add_argument(
            "--model",
            action="append",
            metavar="app.Model",
            help="Repeat for each resource model. Default all stored resource models.",
        )
        p_sweep.add_argument(
            "--reader", action="append", required=True, metavar="TYPE:ID[#relation]"
        )
        p_sweep.add_argument(
            "--candidate",
            action="append",
            required=True,
            metavar="NAME=value",
            help="Repeat for each REBAC setting. Use JSON values or bare strings.",
        )
        p_sweep.add_argument("--seed", type=int, default=0)
        p_sweep.add_argument("--output", required=True, help="Write the JSON report here.")
        p_sweep.add_argument(
            "--i-know-this-resets-kept-statements",
            action="store_true",
            help="Allow the sweep when DEBUG is off.",
        )

        p_mig = sub.add_parser(
            "migrate-storage",
            help="Copy rows between denormalized and registry storage shapes.",
        )
        p_mig.add_argument(
            "--from",
            dest="src",
            choices=("denormalized", "registry"),
            default=None,
            help="Source shape (default: opposite of --to).",
        )
        p_mig.add_argument(
            "--to",
            dest="dst",
            choices=("denormalized", "registry"),
            required=True,
            help="Destination shape.",
        )
        p_mig.add_argument("--batch", type=int, default=None, help="Override batch size.")
        p_mig.add_argument("--dry-run", action="store_true", help="Report counts without writes.")
        p_mig.add_argument("--database", default=None, choices=tuple(connections))
        p_mig.add_argument(
            "--replace",
            action="store_true",
            help="Delete destination rows and copy the source in one transaction; stop writes until cutover.",
        )

        p_grant = sub.add_parser("grant", help="Grant direct membership idempotently.")
        p_grant.add_argument("container", help="Container or role as TYPE:ID.")
        p_grant.add_argument("subject", help="Subject as TYPE:ID[#relation].")
        p_grant.add_argument("--caveat", default="", help="Caveat name.")
        p_grant.add_argument("--caveat-context", help="Caveat context as a JSON object.")

        p_revoke = sub.add_parser("revoke", help="Revoke exact direct membership.")
        p_revoke.add_argument("container", help="Container or role as TYPE:ID.")
        p_revoke.add_argument("subject", help="Subject as TYPE:ID[#relation].")
        p_revoke.add_argument(
            "--caveat", default="", help="Deprecated and ignored; revoke uses identity."
        )
        p_revoke.add_argument("--strict", action="store_true", help="Fail if no membership exists.")

        p_rels = sub.add_parser("relationships", help="List stored relationship tuples.")
        p_rels.add_argument("--resource", help="Exact resource as TYPE:ID.")
        p_rels.add_argument("--subject", help="Exact subject as TYPE:ID[#relation].")
        p_rels.add_argument("--relation", help="Exact relation name.")
        p_rels.add_argument("--limit", type=int, help="Maximum rows (default: unlimited).")

        p_lineage = sub.add_parser(
            "lineage",
            help=(
                "List rows whose lineage path disagrees with their parent chain. Read only. "
                "Checks every lineage relation of the policy, or one TYPE with --binding."
            ),
        )
        p_lineage.add_argument("types", nargs="*", help="Resource types to check (default: all).")
        p_lineage.add_argument(
            "--binding", help="Lineage declaration JSON for one TYPE before adoption."
        )
        p_lineage.add_argument("--batch-size", type=int, default=1000, help="Rows per statement.")
        p_lineage.add_argument("--limit", type=int, default=20, help="Rows listed per relation.")
        p_lineage.add_argument("--database", default=None, help="Database alias to read.")
        p_lineage.add_argument(
            "--check", action="store_true", help="Exit with an error if any row disagrees."
        )

        unset_help = (
            "List relationship rows whose resource or subject id is empty or 'None', and "
            "users, groups and registered subjects whose id attribute is unset or 'None'. "
            "Read only, and runs without the system checks."
        )
        p_unset = sub.add_parser(
            "unset-ids", help=unset_help, description=f"{unset_help} {_REMOVE_EXACTLY}"
        )
        p_unset.add_argument(
            "--noncanonical",
            action="store_true",
            help="Also scan model-backed stored relationship IDs for non-canonical values.",
        )
        p_unset.add_argument(
            "--check",
            action="store_true",
            help=(
                f"Exit {_LISTED} if anything is listed, or {_NOT_EXAMINED} if nothing is "
                f"listed and something could not be examined. Without the relationship table "
                f"the command exits {_NO_TABLE}, with or without --check."
            ),
        )

    def get_check_kwargs(self, options: dict[str, Any]) -> dict[str | None, Any]:
        """Check the command's selected store, not every configured connection."""
        from django.db import DEFAULT_DB_ALIAS, router

        from ...conf import app_settings
        from ...models import active_relationship_model

        using = options.get("database")
        if using is None:
            using = (
                DEFAULT_DB_ALIAS
                if app_settings.problem("REBAC_LOCAL_BACKEND_STORAGE") is not None
                else router.db_for_write(active_relationship_model())
            )
        return {**super().get_check_kwargs(options), "databases": [using]}

    def execute(self, *args: Any, **options: Any) -> Any:
        if options.get("cmd") == "unset-ids":
            # The finder is for an upgrade in progress, which a check error can be part of.
            options["skip_checks"] = True
        if options.get("cmd") in {"sync", "migrate-storage"}:
            from ..._storage import copying_storage
            from ...checks import _repairing_schema

            schema_token = _repairing_schema.set(True)
            storage_token = (
                copying_storage.set(True) if options["cmd"] == "migrate-storage" else None
            )
            try:
                return super().execute(*args, **options)
            finally:
                if storage_token is not None:
                    copying_storage.reset(storage_token)
                _repairing_schema.reset(schema_token)
        return super().execute(*args, **options)

    def handle(self, *args: Any, **options: Any) -> None:
        cmd = options["cmd"]
        if options.get("skip_checks") and (
            cmd in {"check", "build-zed"} or (cmd == "sync" and options["check"])
        ):
            # call_command skips startup checks by default. These inspection
            # commands still report export compatibility, without reporting it
            # twice when Django has already run the ordinary system checks.
            from ...checks import check_schema_sources

            diagnostics = check_schema_sources()
            for issue in diagnostics:
                if (
                    issue.id in {"rebac.W010", "rebac.W023", "rebac.W024"}
                    and not issue.is_silenced()
                ):
                    self.stderr.write(self.style.WARNING(str(issue)))
        if cmd == "sync":
            self._handle_sync(options)
        elif cmd == "check":
            self._handle_check()
        elif cmd == "build-zed":
            self._handle_build_zed(options)
        elif cmd == "explain":
            self._handle_explain(options)
        elif cmd in {"scope-sizes", "sweep"}:
            from django.conf import settings

            if not settings.DEBUG and not options["i_know_this_resets_kept_statements"]:
                raise CommandError(
                    f"With DEBUG off, {cmd} requires --i-know-this-resets-kept-statements."
                )
            try:
                targets = (
                    [apps.get_model(label) for label in options["model"]]
                    if options["model"]
                    else None
                )
                readers = [_subject_ref(value) for value in options["reader"]]
            except (LookupError, ValueError) as exc:
                message = "Invalid model or reader." if cmd == "scope-sizes" else str(exc)
                raise CommandError(message) from exc
            if cmd == "scope-sizes":
                self._handle_scope_sizes(options, targets, readers)
            else:
                self._handle_sweep(options, targets, readers)
        elif cmd == "migrate-storage":
            self._handle_migrate_storage(options)
        elif cmd == "unset-ids":
            self._handle_unset_ids(options)
        elif cmd == "lineage":
            self._handle_lineage_check(options)
        elif cmd in {"grant", "revoke", "relationships"}:
            try:
                if cmd == "grant":
                    self._handle_grant(options)
                elif cmd == "revoke":
                    self._handle_revoke(options)
                else:
                    self._handle_relationships(options)
            except (ValueError, SchemaError) as exc:
                raise CommandError(str(exc)) from exc
        else:
            raise CommandError(f"Unknown subcommand: {cmd}")

    def _handle_scope_sizes(
        self, options: dict[str, Any], targets: list[type[Model]] | None, readers: list[SubjectRef]
    ) -> None:
        from contextlib import closing

        from ...testing import scope_sizes

        records = scope_sizes(targets, readers, lift_limits=options["lift_limits"])
        total = issues = 0
        try:
            with closing(records), Path(options["output"]).open("w", encoding="utf-8") as output:
                for record in records:
                    output.write(json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n")
                    total += 1
                    issues += bool(record["issues"])
        except (ValueError, OSError) as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(f"{total} records, {issues} with issues")

    def _handle_sweep(
        self, options: dict[str, Any], targets: list[type[Model]] | None, readers: list[SubjectRef]
    ) -> None:
        from ...testing import sweep

        candidate: dict[str, Any] = {}
        for pair in options["candidate"]:
            name, sep, raw = pair.partition("=")
            if not sep or not name or name in candidate:
                raise CommandError("Supply each candidate setting once as NAME=value.")
            try:
                value = json.loads(raw)
            except json.JSONDecodeError:
                value = raw
            candidate[name] = value

        try:
            report = sweep(targets, readers, control={}, candidate=candidate, seed=options["seed"])
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        cells = report["cells"]
        try:
            Path(options["output"]).write_text(
                json.dumps(report, sort_keys=True, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
        except OSError as exc:
            raise CommandError(f"Cannot write sweep report: {exc}") from exc
        failed = sum(not cell["equal"] for cell in cells)
        self.stdout.write(
            f"Sweep seed {report['seed']}, {len(cells)} cells, {failed} failed, "
            f"interleaved reuse {report['interleaved']}."
        )
        for issue in report["issues"]:
            self.stdout.write(issue)
        if not report["equal"]:
            raise CommandError("Sweep failed." if cells else "Sweep selected no cells.")

    # ---------- relationships ----------

    def _handle_grant(self, options: dict[str, Any]) -> None:
        from ... import memberships, roles

        container = _container_ref(options["container"])
        subject = _subject_ref(options["subject"])
        context = None
        if options["caveat_context"] is not None:
            if not options["caveat"]:
                raise CommandError("--caveat-context requires a non-empty --caveat")
            try:
                context = json.loads(options["caveat_context"])
            except ValueError as exc:
                raise CommandError(f"--caveat-context must be valid JSON: {exc}") from exc
            if not isinstance(context, dict):
                raise CommandError("--caveat-context must be a JSON object")
        _require_known_types(container.resource_type, subject.subject_type)
        if roles.is_role_type(container.resource_type):
            row = roles.grant(
                actor=subject,
                role=container,
                caveat_name=options["caveat"],
                caveat_context=context,
            )
        else:
            row = memberships.grant(
                subject=subject,
                container=container,
                caveat_name=options["caveat"],
                caveat_context=context,
            )
        self.stdout.write(str(row))

    def _handle_revoke(self, options: dict[str, Any]) -> None:
        from ... import memberships, roles

        container = _container_ref(options["container"])
        subject = _subject_ref(options["subject"])
        _require_known_types(container.resource_type, subject.subject_type)
        if options["caveat"]:
            self.stderr.write(
                "--caveat is deprecated and ignored; revoke uses relationship identity."
            )
        if roles.is_role_type(container.resource_type):
            count = roles.revoke(actor=subject, role=container)
        else:
            count = memberships.revoke(subject=subject, container=container)
        if options["strict"] and count == 0:
            raise CommandError(
                f"No membership found: {container}#{memberships.MEMBER_RELATION} @ {subject}"
            )
        self.stdout.write(str(count))

    def _handle_relationships(self, options: dict[str, Any]) -> None:
        from ...models import RelationshipRegistry, active_relationship_model

        limit = options["limit"]
        if limit is not None and limit < 0:
            raise CommandError("--limit must be non-negative")
        relationship_model = active_relationship_model()
        rows = cast(
            "RelationshipQuerySet | RelationshipRegistryQuerySet",
            relationship_model.objects.all(),
        ).order_by_resource()
        if relationship_model is RelationshipRegistry:
            rows = cast("RelationshipRegistryQuerySet", rows).select_related(
                "resource_fk", "subject_fk"
            )
        if options["resource"] is not None:
            resource = _container_ref(options["resource"])
            rows = rows.for_resource(resource.resource_type, resource.resource_id)
        if options["subject"] is not None:
            subject = _subject_ref(options["subject"])
            rows = rows.for_subject(
                subject.subject_type, subject.subject_id, subject.optional_relation
            )
        if options["relation"] is not None:
            rows = rows.filter(relation=options["relation"])
        if limit is not None:
            rows = rows[:limit]
        for row in rows.iterator():
            self.stdout.write(str(row))

    # ---------- lineage paths ----------

    def _handle_lineage_check(self, options: dict[str, Any]) -> None:
        from ...backends import backend
        from ...field_backing import _resolve_lineage_backing
        from ...schema.ast import (
            AllowedSubject,
            Definition,
            LineageBinding,
            Relation,
            _lineage_from_dict,
        )

        if options["batch_size"] < 1 or options["limit"] < 0:
            raise CommandError("--batch-size must be positive and --limit non-negative")
        schema = backend().schema()
        types = list(options["types"])
        relations: list[tuple[Definition, Relation]] = []
        if options["binding"] is not None:
            if len(types) != 1:
                raise CommandError("--binding needs exactly one TYPE")
            try:
                value = json.loads(options["binding"])
                if not isinstance(value, dict):
                    raise ValueError("lineage binding must be a JSON object")
                binding = _lineage_from_dict(value)
            except (ValueError, TypeError) as exc:
                raise CommandError(str(exc)) from exc
            relation = Relation("lineage", (AllowedSubject(types[0]),), backing=binding)
            relations.append((Definition(types[0], (relation,), ()), relation))
        else:
            for definition in sorted(schema.definitions, key=lambda d: d.resource_type):
                if types and definition.resource_type not in types:
                    continue
                relations.extend(
                    (definition, relation)
                    for relation in sorted(definition.relations, key=lambda r: r.name)
                    if isinstance(relation.backing, LineageBinding)
                )
        total = 0
        for definition, relation in relations:
            try:
                resolved = _resolve_lineage_backing(definition, relation)
            except ValueError as exc:
                raise CommandError(f"{definition.resource_type}#{relation.name}: {exc}") from exc
            found: set[str] = set()
            shown: set[str] = set()
            for identity, reason in resolved.disagreements(
                using=options["database"], batch=options["batch_size"]
            ):
                if identity in shown or len(shown) < options["limit"]:
                    self.stdout.write(f"  {definition.resource_type}:{identity}: {reason}")
                    shown.add(identity)
                found.add(identity)
            self.stdout.write(
                f"{definition.resource_type}#{relation.name}: {len(found)} row(s) disagree"
            )
            total += len(found)
        if options["check"] and total:
            raise CommandError(f"{total} row(s) disagree with their parent chain")

    # ---------- unset ids ----------

    def _handle_unset_ids(self, options: dict[str, Any]) -> None:
        """List the rows and principals an unset id leaves behind.

        Rows: a resource or subject id that is empty or the text ``"None"``, which
        earlier versions stored for a subject resolved from an instance whose id
        attribute was unset (``str(None)``), and which a direct write to the
        relationship models can still store. Principals: users, groups and
        ``@rebac_subject`` models whose id attribute is ``None``, empty or
        ``"None"``; ``to_subject_ref()`` refuses the first two, and the third holds
        every row stored under ``"None"``. Read only. What it cannot examine (a
        setting it needs that has no safe reading, an id attribute that is not a
        stored field) it says on standard error, and ``--check`` does not pass.
        """
        from ..._id import subject_id_attr
        from ...codec import identity_codec
        from ...conf import _WrongSettingType
        from ...errors import SchemaError
        from ...models import RelationshipRegistry, active_relationship_model
        from ...resources import (
            model_for_resource_type,
            model_for_subject_type,
            model_resource_type,
        )

        codecs: dict[tuple[str, str], Any] = {}
        listed = rows_listed = 0
        not_examined: list[str] = []
        try:
            relationship_model = active_relationship_model()
        except _WrongSettingType as exc:
            not_examined.append(f"relationship rows: {exc}")
        else:
            missing = _missing_tables(relationship_model)
            if missing:
                raise CommandError(
                    f"The relationship table{'s' if len(missing) > 1 else ''} "
                    f"{', '.join(missing)} {'are' if len(missing) > 1 else 'is'} not there: "
                    "run manage.py migrate, then run unset-ids again.",
                    returncode=_NO_TABLE,
                )
            rows = cast(
                "RelationshipQuerySet | RelationshipRegistryQuerySet",
                relationship_model.objects.using(router.db_for_write(relationship_model)).all(),
            ).order_by_resource()
            if not options["noncanonical"]:
                rows = rows.filter(Q(resource_id__in=_UNSET_IDS) | Q(subject_id__in=_UNSET_IDS))
            if relationship_model is RelationshipRegistry:
                rows = cast("RelationshipRegistryQuerySet", rows).select_related(
                    "resource_fk", "subject_fk"
                )
            for row in rows.iterator(chunk_size=1000):
                unset = [
                    f"{side} id is {value!r}"
                    for side, value in (("resource", row.resource_id), ("subject", row.subject_id))
                    if value in _UNSET_IDS
                ]
                if options["noncanonical"]:
                    for side, type_, value in (
                        ("resource", row.resource_type, row.resource_id),
                        ("subject", row.subject_type, row.subject_id),
                    ):
                        if value in _UNSET_IDS or (side == "subject" and value == "*"):
                            continue
                        key = (side, type_)
                        if key not in codecs:
                            try:
                                if side == "resource":
                                    model = model_for_resource_type(type_)
                                    codecs[key] = (
                                        identity_codec(model) if model is not None else None
                                    )
                                else:
                                    mapping = model_for_subject_type(type_)
                                    codecs[key] = (
                                        identity_codec(*mapping) if mapping is not None else None
                                    )
                            except SchemaError as exc:
                                codecs[key] = None
                                not_examined.append(f"{side} {type_}: {exc}")
                        codec = codecs[key]
                        if codec is not None and not codec.is_canonical(value, using=rows.db):
                            unset.append(f"{side} id is non-canonical: {value!r}")
                if unset:
                    self.stdout.write(f"{row}\t{', '.join(unset)}")
                    rows_listed += 1
        listed += rows_listed
        for label, model, registered in _principal_models():
            try:
                # A model-owned subject is named by its resource identity, as to_subject_ref does.
                if registered is None or model_resource_type(model):
                    attr = subject_id_attr(model)
                else:
                    attr = registered
            except _WrongSettingType as exc:
                not_examined.append(f"{label}: {exc}")
                continue
            missing = _missing_tables(model)
            if missing:
                not_examined.append(f"{label}: its table {missing[0]} is not there (migrate)")
                continue
            field = _stored_field(model, attr)
            if field is None:
                not_examined.append(
                    f"{label}: {attr} is not a stored field, so no query can select its rows. "
                    f'Examine them in Python: [obj.pk for obj in apps.get_model("{label}")'
                    f'._base_manager.iterator() if operator.attrgetter("{attr}")(obj) in '
                    '(None, "", "None")]'
                )
                continue
            unset_q = Q(**{f"{attr}__isnull": True})
            if isinstance(field, (models.CharField, models.TextField)):
                unset_q |= Q(**{f"{attr}__in": _UNSET_IDS})
            for pk, value in (
                model._base_manager.filter(unset_q).order_by("pk").values_list("pk", attr)
            ):
                self.stdout.write(f"{label} pk={pk!r}\t{attr} is {value!r}")
                listed += 1
        for line in not_examined:
            self.stderr.write(f"Not examined: {line}")
        if rows_listed:
            self.stderr.write(_REMOVE_EXACTLY)
        if not options["check"]:
            return
        if listed:
            raise CommandError(
                f"{listed} relationship rows and principals have an unset or non-canonical id.",
                returncode=_LISTED,
            )
        if not_examined:
            raise CommandError(
                f"Nothing listed, but {len(not_examined)} could not be examined (above).",
                returncode=_NOT_EXAMINED,
            )

    # ---------- sync ----------

    def _handle_sync(self, options: dict[str, Any]) -> None:
        from django.db import router, transaction

        from ...backends import reset_backend
        from ...models import SchemaDefinition
        from ...models.generation import SchemaGeneration, schema_write_atomic
        from ...models.policy_reach import PolicyWriteReport
        from ...models.schema_write import schema_index_write

        check_only = options["check"]
        force = options["force_overwrite"]
        prune_stale = options["prune_stale"]
        only_package = options.get("package")
        if (force or prune_stale) and not check_only and not options["yes"]:
            flag = "--force-overwrite" if force else "--prune-stale"
            if not sys.stdin.isatty():
                raise CommandError(f"Non-interactive {flag} requires --yes.")
            action = (
                "Overwrite admin-edited schema rows and delete stale policy rows"
                if force
                else "Retire stale package-owned policy and its relationships"
            )
            answer = input(f"{action}? Type 'yes': ")
            if answer != "yes":
                raise CommandError(f"{flag} cancelled; no changes made.")

        installed = InstalledSources()
        # The first refusal stops the sync, before any source after it is read.
        refusal = next(installed.refusals(), None)
        if refusal is not None:
            if refusal.cause is not None:
                raise refusal.cause
            errors, summary = _worded(refusal)
            for error in errors:
                self.stderr.write(self.style.ERROR(error))
            raise CommandError(summary)
        sources = [
            source
            for source in installed.sources
            if not only_package or only_package == source.app_config.name
        ]
        source_owners = (
            {
                external_id: source.app_config.name
                for source in installed.sources
                for external_id in sorted(_schema_external_ids(source.schema))
            }
            if force or prune_stale
            else None
        )

        alias = options.get("database") or router.db_for_write(SchemaDefinition)
        report = PolicyWriteReport()
        try:
            with schema_write_atomic(alias):
                # This also creates the row when fixtures loaded policy without it.
                # Hold this lock outside the trial savepoint until acceptance/rollback.
                SchemaGeneration.objects.lock(alias)
                with transaction.atomic(using=alias):
                    with schema_index_write(
                        alias,
                        audit_target="rebac sync",
                        publish=True,
                        allow_stale_overrides=options["allow_stale_overrides"],
                        report=report,
                    ):
                        drift = self._apply_schema_sources(
                            sources,
                            force=force,
                            using=alias,
                            prune_stale=prune_stale,
                            only_package=only_package,
                            source_owners=source_owners,
                        )
                    # Validation and audit use the real resulting state before rollback.
                    if check_only:
                        transaction.set_rollback(True, using=alias)
                if check_only:
                    # Include a missing lock row's creation in check's rollback.
                    transaction.set_rollback(True, using=alias)
        except SchemaError as exc:
            raise CommandError(
                str(exc).replace(
                    "schema_changes(allow_stale_overrides=True)", "--allow-stale-overrides"
                )
            ) from exc
        finally:
            if report.before_stale is not None:
                self.stdout.write(f"Already-stale overrides before sync: {report.before_stale}.")
            for row in report.newly_stale:
                self.stderr.write(
                    self.style.WARNING(
                        f"rebac.W010: Override {row.pk} ({row.kind}) would lose its target "
                        "or a local expression reference."
                    )
                )
            if options["allow_stale_overrides"]:
                for issue in report.uninspectable:
                    self.stderr.write(self.style.WARNING(f"Confirmed uninspectable reach: {issue}"))
            reset_backend()  # A trial write may have invalidated/read process caches.
        if check_only:
            if drift:
                raise CommandError("Schema drift detected. Run `rebac sync` to apply.")
            self.stdout.write(self.style.SUCCESS("OK — no drift."))
        else:
            self.stdout.write(self.style.SUCCESS("Sync complete."))

    def _apply_schema_sources(
        self,
        sources: list[SchemaSource],
        *,
        force: bool,
        using: str,
        prune_stale: bool = False,
        only_package: str | None = None,
        source_owners: dict[str, str] | None = None,
    ) -> bool:
        from ...models import SchemaCaveat, SchemaDefinition, SchemaPermission, SchemaRelation
        from ...models.generation import schema_write_atomic

        any_drift = False
        expected_by_package: dict[str, set[str]] = {}
        for app_config, schema_path, schema in sources:
            package_name = app_config.name

            self.stdout.write(f"-> {package_name} ({schema_path})")

            with schema_write_atomic(using):
                expected_external_ids = _schema_external_ids(schema)
                expected_by_package[package_name] = expected_external_ids
                batch = _SyncBatch(schema, package=package_name, using=using)
                # True retires every tuple for a new backing; False retires
                # only expiring tuples when the relation loses expiration.
                retired_tuples: dict[tuple[str, str], bool] = {}
                sync = partial(
                    self._sync_row,
                    batch,
                    force=force,
                    transfer_ownership=prune_stale or force,
                )

                # Caveats first (definitions reference them).
                for caveat in schema.caveats:
                    payload: dict[str, Any] = {
                        "params": [{"name": p.name, "type": p.type} for p in caveat.params],
                        "expression": caveat.expression,
                    }
                    any_drift |= sync(
                        SchemaCaveat,
                        {"name": caveat.name},
                        payload,
                        _external_id("caveat", caveat.name),
                    )

                for d in schema.definitions:
                    natural_key = {"resource_type": d.resource_type}
                    eid = _external_id("definition", d.resource_type)
                    any_drift |= sync(SchemaDefinition, natural_key, {}, eid)
                    schema_def = batch.row(SchemaDefinition, natural_key)
                    if schema_def is None:
                        continue
                    for r in d.relations:
                        relation_key = {"definition": schema_def, "name": r.name}
                        old_relation = batch.row(SchemaRelation, relation_key)
                        was_stored = old_relation is not None and old_relation.backing is None
                        had_expiration = old_relation is not None and old_relation.with_expiration
                        allowed = [
                            {
                                "type": s.type,
                                "relation": s.relation,
                                "wildcard": s.wildcard,
                                "with_caveat": s.with_caveat,
                                "id": s.id,
                            }
                            for s in r.allowed_subjects
                        ]
                        payload = {
                            "allowed_subjects": allowed,
                            "backing": backing_to_dict(r.backing),
                            "caveat": "",
                            "with_expiration": r.with_expiration,
                        }
                        any_drift |= sync(
                            SchemaRelation,
                            relation_key,
                            payload,
                            _external_id("relation", d.resource_type, r.name),
                        )
                        if (
                            was_stored
                            and old_relation is not None
                            and old_relation.backing is not None
                        ):
                            retired_tuples[d.resource_type, r.name] = True
                        elif (
                            had_expiration
                            and old_relation is not None
                            and not old_relation.with_expiration
                        ):
                            retired_tuples[d.resource_type, r.name] = False
                    for p in d.permissions:
                        any_drift |= sync(
                            SchemaPermission,
                            {"definition": schema_def, "name": p.name},
                            {"expression": p.raw_text or "<expr>"},
                            _external_id("permission", d.resource_type, p.name),
                        )
                batch.flush()
                if prune_stale and retired_tuples:
                    from ...models import active_relationship_model
                    from ...models.schema_write import schema_audit_decision
                    from ...relationships import _delete_audited

                    model = active_relationship_model()
                    alias = router.db_for_write(model)
                    if alias != using or not router.allow_migrate_model(alias, model):
                        raise CommandError(
                            "--prune-stale must write policy and relationships on one database "
                            "that hosts the relationship model."
                        )
                    for (type_, name), backing_added in sorted(retired_tuples.items()):
                        rows = model.objects.using(alias).filter(resource_type=type_, relation=name)
                        if not backing_added:
                            rows = rows.filter(expires_at__isnull=False)
                        count, _ = _delete_audited(rows, auditing=schema_audit_decision(using))
                        reason = "new backing" if backing_added else "removed expiration"
                        self.stdout.write(
                            f"  - {count} relationship(s) retired for {reason} {type_}#{name}"
                        )
                any_drift |= self._prune_schema_children(
                    batch, force=force, using=using, retire=prune_stale
                )

                if not prune_stale:
                    drift = self._prune_package_records(
                        package=package_name,
                        keep_external_ids=expected_external_ids,
                        force=force,
                        using=using,
                        source_owners=source_owners,
                    )
                    any_drift = any_drift or drift

        if prune_stale:
            from ...models import PackageManagedRecord

            managed = PackageManagedRecord.objects.using(using).all()
            if only_package is not None:
                managed = managed.filter(package=only_package)
            for package in sorted(set(managed.values_list("package", flat=True))):
                drift = self._prune_package_records(
                    package=package,
                    keep_external_ids=expected_by_package.get(package, set()),
                    force=force,
                    using=using,
                    source_owners=source_owners,
                    retire=True,
                )
                any_drift = any_drift or drift

        return any_drift

    def _sync_row(
        self,
        batch: _SyncBatch,
        model_cls: Any,
        natural_key: dict[str, Any],
        payload: dict[str, Any],
        external_id: str,
        *,
        force: bool,
        transfer_ownership: bool = False,
    ) -> bool:
        """Decide one schema row, respecting `no_update`; ``batch`` writes it. True if drifted."""
        from django.contrib.contenttypes.models import ContentType

        from ...models import PackageManagedRecord

        using = batch.using
        content_hash = self._hash_payload({**natural_key, **payload})
        existing = batch.row(model_cls, natural_key)
        record = batch.records.get(external_id)

        if existing is None:
            # Fresh.
            batch.claim(batch.create(model_cls, natural_key, payload), external_id, content_hash)
            return True

        transferred = False
        if record is None and transfer_ownership:
            ct = ContentType.objects.db_manager(using).get_for_model(model_cls)
            claims = list(
                PackageManagedRecord.objects.using(using)
                .filter(external_id=external_id, target_ct=ct, target_pk=existing.pk)
                .order_by("pk")[:2]
            )
            if len(claims) > 1:
                raise CommandError(f"Ambiguous source ownership for {external_id!r}.")
            if claims:
                record = batch.records[external_id] = claims[0]
                record.package = batch.package
                record.save(using=using, update_fields=["package"])
                transferred = True

        # Already present. Decide based on the actual row payload, not just
        # the provenance hash: an out-of-band edit can leave the
        # PackageManagedRecord untouched while the live schema row drifts.
        if record is None:
            # Orphan adoption — claim ownership.
            batch.update(existing, payload)
            batch.claim(existing, external_id, content_hash)
            return True

        actual_hash = self._row_hash(existing)
        if actual_hash == content_hash:
            if record.content_hash != content_hash:
                batch.refresh(record, content_hash)
            return transferred  # An ownership-only move is drift too.

        # A row that still holds what the last sync wrote was not edited: the
        # package's declaration changed, and sync applies it. A ``no_update``
        # row edited since is kept unless forced.
        edited = actual_hash != record.content_hash
        kept = edited and record.no_update
        cause = "admin-edited" if edited else "declaration changed"
        if kept and not force:
            batch.kept.append(existing)
            hint = "--force-overwrite to apply"
            self.stdout.write(self.style.WARNING(f"  ! drift: {external_id} ({cause}; {hint})"))
            return True
        batch.update(existing, payload)
        batch.refresh(record, content_hash)
        self.stdout.write(f"  ~ updated: {external_id} ({cause})")
        return True

    def _prune_schema_children(
        self,
        batch: _SyncBatch,
        *,
        force: bool,
        using: str = "default",
        retire: bool = False,
    ) -> bool:
        """Remove the relation and permission rows a package schema no longer declares.

        A managed row that still holds what the last sync wrote is pruned with
        its record: the package's declaration removed it. ``force``
        (``--force-overwrite``) deletes every stale row; otherwise the rows
        ``_kept_children`` names are kept and reported. ``retire``
        (``--prune-stale``) leaves managed rows to the record pass, which also
        deletes the tuples naming a retired relation; forced, they go here.
        True if a stale row is kept or pruned.
        """
        from django.contrib.contenttypes.models import ContentType

        from ...models import PackageManagedRecord, SchemaPermission, SchemaRelation

        stale = {
            model_cls: batch.stale(model_cls) for model_cls in (SchemaRelation, SchemaPermission)
        }
        rows = [row for model_rows in stale.values() for row in model_rows]
        if not rows:
            return False
        cts = {
            model_cls: ContentType.objects.db_manager(using).get_for_model(model_cls)
            for model_cls in stale
        }
        kept: dict[Any, str] = {}
        if not force:
            kept = self._kept_children(batch, stale, cts, retire=retire)
        for row in rows:
            hint = kept.get(row, "")
            if hint:
                self.stdout.write(
                    self.style.WARNING(f"  ! drift: stale {type(row).__name__} {row} ({hint})")
                )
        pruned = {
            model_cls: [row for row in model_rows if row not in kept]
            for model_cls, model_rows in stale.items()
        }
        if retire and pruned[SchemaRelation]:
            deleted = self._delete_stale_relationships(
                {
                    _external_id("relation", row.definition.resource_type, row.name)
                    for row in pruned[SchemaRelation]
                },
                using=using,
            )
            self._report_retired_tuples(deleted)
        for model_cls, model_rows in pruned.items():
            if not model_rows:
                continue
            target_pks = [row.pk for row in model_rows]
            PackageManagedRecord.objects.using(using).filter(
                target_ct=cts[model_cls], target_pk__in=target_pks
            ).delete()
            model_cls.objects.using(using).filter(pk__in=target_pks).delete()
            for row in model_rows:
                self.stdout.write(f"  - pruned: stale {model_cls.__name__} {row}")
        return True

    def _kept_children(
        self,
        batch: _SyncBatch,
        stale: dict[Any, list[Any]],
        cts: dict[Any, Any],
        *,
        retire: bool,
    ) -> dict[Any, str]:
        """The stale rows an unforced sync keeps, each with the reason it reports.

        A ``no_update`` row edited since the last sync, and an unmanaged row (a
        consumer's own addition), are kept. So is a row a kept permission of
        its definition names, which would otherwise name nothing, and, for a
        relation that stores tuples, one that tuples still hold: SpiceDB
        refuses to drop such a relation. A field-, const- or attribute-backed
        relation stores none.
        """
        from ...models import PackageManagedRecord, SchemaPermission, SchemaRelation

        rows = {
            (cts[type(row)].pk, row.pk): row for model_rows in stale.values() for row in model_rows
        }
        targets = [
            Q(target_ct=cts[model_cls], target_pk__in=[row.pk for row in model_rows])
            for model_cls, model_rows in stale.items()
            if model_rows
        ]
        edited: dict[Any, bool] = {}  # A managed row: whether a no_update record keeps it.
        records = PackageManagedRecord.objects.using(batch.using).filter(
            Q(*targets, _connector=Q.OR)
        )
        for ct, pk, content_hash, no_update in records.values_list(
            "target_ct", "target_pk", "content_hash", "no_update"
        ):
            row = rows[(ct, pk)]
            changed = content_hash != self._row_hash(row)
            edited[row] = edited.get(row, False) or (changed and no_update)
        kept: dict[Any, str] = {}
        for row in rows.values():
            if row not in edited:
                kept[row] = "unmanaged; --force-overwrite to delete"
            elif retire:
                kept[row] = "retired by --prune-stale"
            elif edited[row]:
                kept[row] = "admin-edited; --prune-stale or --force-overwrite to delete"
        if retire:
            return kept

        prunable = {
            (row.definition.resource_type, row.name): row
            for row in rows.values()
            if row not in kept
        }
        holding = [row for row in batch.kept if isinstance(row, SchemaPermission)]
        holding += [row for row in stale[SchemaPermission] if row in kept]
        while holding:  # A permission kept for what another names may name more.
            names, holding = self._named_by(holding), []
            for key, permission in names.items():
                row = prunable.pop(key, None)
                if row is None:
                    continue
                kept[row] = (
                    f"named by kept permission {permission}; "
                    "--prune-stale or --force-overwrite to delete"
                )
                if isinstance(row, SchemaPermission):
                    holding.append(row)

        stored = {
            key: row
            for key, row in prunable.items()
            if isinstance(row, SchemaRelation) and row.backing is None
        }
        for key, count in self._relationship_counts(stored).items():
            kept[stored[key]] = f"{count} relationship(s) remain; delete them or --prune-stale"
        return kept

    @staticmethod
    def _named_by(permissions: list[Any]) -> dict[tuple[str, str], str]:
        """What ``permissions`` name on their definitions, by ``(type, name)``: the permission.

        Against definitions holding only these permissions, every other
        relation or permission they reference is a reference issue.
        """
        from ...schema.ast import Definition, Permission
        from ...schema.parser import parse_permission_expression, reference_issues

        by_type: dict[str, list[Permission]] = {}
        for row in sorted(permissions, key=lambda row: (row.definition.resource_type, row.name)):
            by_type.setdefault(row.definition.resource_type, []).append(
                Permission(row.name, parse_permission_expression(row.expression), row.expression)
            )
        schema = Schema(
            definitions=[
                Definition(resource_type, (), tuple(rules))
                for resource_type, rules in by_type.items()
            ]
        )
        names: dict[tuple[str, str], str] = {}
        for issue in reference_issues(schema):
            names.setdefault(
                (issue.resource_type, issue.name), f"{issue.resource_type}#{issue.permission}"
            )
        return names

    def _prune_package_records(
        self,
        *,
        package: str,
        keep_external_ids: set[str],
        force: bool,
        using: str = "default",
        source_owners: dict[str, str] | None = None,
        retire: bool = False,
    ) -> bool:
        """Remove the managed records (and their rows) a package no longer declares.

        ``force`` and ``retire`` transfer records another source now owns.
        ``retire`` (``--prune-stale``) also deletes tuples naming a retired
        definition, relation or caveat.
        """
        from ...models import PackageManagedRecord

        schema_prefixes = ("caveat:", "definition:", "relation:", "permission:")
        stale = [
            record
            for record in PackageManagedRecord.objects.using(using).filter(package=package)
            if record.external_id.startswith(schema_prefixes)
            and record.external_id not in keep_external_ids
        ]
        if not stale:
            return False
        if not (force or retire):
            for record in stale:
                self.stdout.write(
                    self.style.WARNING(
                        f"  ! drift: stale managed row {record.external_id} "
                        "(--prune-stale or --force-overwrite to delete)"
                    )
                )
            return True

        retired_ids = self._retired_ids(stale, source_owners)
        if retire:
            self._report_retired_tuples(self._delete_stale_relationships(retired_ids, using=using))
        for record in sorted(
            stale, key=lambda record: _stale_record_prune_order(record.external_id)
        ):
            owner = source_owners.get(record.external_id) if source_owners is not None else None
            if owner is not None:
                claimed = (
                    PackageManagedRecord.objects.using(using)
                    .filter(
                        package=owner,
                        external_id=record.external_id,
                    )
                    .exclude(pk=record.pk)
                    .exists()
                )
                if not claimed:
                    record.package = owner
                    record.save(using=using, update_fields=["package"])
                    continue
            else:
                target = record.target
                if target is not None:
                    target.delete(using=using)
            record.delete(using=using)
        return True

    @staticmethod
    def _retired_ids(stale: list[Any], source_owners: dict[str, str] | None) -> set[str]:
        return {
            record.external_id
            for record in stale
            if source_owners is None or record.external_id not in source_owners
        }

    def _report_retired_tuples(self, counts: dict[str, int]) -> None:
        for fragment, count in sorted(counts.items()):
            if count:
                self.stdout.write(f"  - {count} relationship(s) naming retired {fragment}")

    @staticmethod
    def _stale_relationship_queries(external_ids: set[str], *, using: str) -> dict[str, Any]:
        """One queryset of stored tuples per retired fragment, on the relationship write alias.

        Tuples are stored on ``router.db_for_write`` of the relationship model,
        which is the alias every other tuple write uses; retirement refuses
        to run against a policy alias that is not that alias rather than
        deleting on the wrong database, and skips a database the router
        does not migrate the model to (as ``cleanup_identities`` does).
        """
        from ...models import active_relationship_model

        model = active_relationship_model()
        write_alias = router.db_for_write(model)
        if write_alias != using:
            raise CommandError(
                f"--prune-stale writes policy on {using!r} but relationships live on "
                f"{write_alias!r}; retire them on one database."
            )
        if not router.allow_migrate_model(using, model):
            return {}
        rows = model.objects.get_queryset().using(using)
        resource_types: set[str] = set()
        relations: set[tuple[str, str]] = set()
        caveats: set[str] = set()
        for external_id in sorted(external_ids):
            kind, _, name = external_id.partition(":")
            if kind == "definition":
                resource_types.add(name)
            elif kind in ("relation", "permission"):
                # A subject relation may name a permission (``type:id#read``).
                resource_type, _, relation = name.partition("#")
                relations.add((resource_type, relation))
            elif kind == "caveat":
                caveats.add(name)
        queries: dict[str, Any] = {}
        for resource_type in sorted(resource_types):
            queries[f"definition {resource_type}"] = cast(
                "models.QuerySet[Any]", rows._identity_filter({"resource_type": resource_type})
            ) | rows._identity_filter({"subject_type": resource_type})
        for resource_type, relation in sorted(relations):
            if resource_type in resource_types:
                continue
            queries[f"relation {resource_type}#{relation}"] = cast(
                "models.QuerySet[Any]",
                rows._identity_filter({"resource_type": resource_type, "relation": relation}),
            ) | rows._identity_filter(
                {"subject_type": resource_type, "optional_subject_relation": relation}
            )
        for caveat in sorted(caveats):
            queries[f"caveat {caveat}"] = rows.filter(caveat_name=caveat)
        return queries

    @staticmethod
    def _relationship_counts(relations: Iterable[tuple[str, str]]) -> dict[tuple[str, str], int]:
        """How many stored tuples hold each ``(resource_type, relation)``, in one statement.

        Read where tuples are written, ``router.db_for_write`` of the
        relationship model; a database the router does not migrate the model
        to stores none. Only relations some tuple holds are returned.
        """
        from django.db.models import Count

        from ...models import active_relationship_model

        pairs = sorted(relations)
        model: Any = active_relationship_model()
        alias = router.db_for_write(model)
        if not pairs or not router.allow_migrate_model(alias, model):
            return {}
        held = (
            model.objects.using(alias)
            .filter(Q(*(Q(resource_type=t, relation=r) for t, r in pairs), _connector=Q.OR))
            .order_by()
            .values("resource_type", "relation")
            .annotate(count=Count("pk"))
        )
        return {(row["resource_type"], row["relation"]): row["count"] for row in held}

    @classmethod
    def _delete_stale_relationships(cls, external_ids: set[str], *, using: str) -> dict[str, int]:
        """Retire the tuples naming a retired definition, relation or caveat.

        Deletes through the active relationship model's queryset, on the
        relationship write alias, inside the sync transaction. In registry
        storage the ``RebacResource`` rows of a retired type go too, as
        ``cleanup_identities`` removes them for deleted objects.
        """
        queries = cls._stale_relationship_queries(external_ids, using=using)
        counts: dict[str, int] = {}
        from ...models.schema_write import schema_audit_decision
        from ...relationships import _delete_audited

        # Retirement belongs to the sync owner's operation and shares its decision.
        auditing = schema_audit_decision(using)
        for fragment, query in queries.items():
            deleted, _ = _delete_audited(query, auditing=auditing)
            counts[fragment] = deleted
        retired_types = sorted(
            external_id.partition(":")[2]
            for external_id in external_ids
            if external_id.startswith("definition:")
        )
        # The registry rows go with the tuples, under the same router guard
        # (no queries: the router refused the database).
        if queries and retired_types and app_settings.REBAC_LOCAL_BACKEND_STORAGE == "registry":
            RebacResource.objects.using(using).filter(resource_type__in=retired_types).delete()
        return counts

    @staticmethod
    def _hash_payload(payload: dict[str, Any]) -> str:
        from ...schema.serialization import digest

        return digest({key: _spelled(value) for key, value in payload.items()})

    @classmethod
    def _row_hash(cls, row: Any) -> str:
        """The content hash of what ``row`` stores: every column but its key.

        A schema row's columns are its natural key and the payload sync writes,
        so this equals the declared hash of the payload the row holds.
        """
        return cls._hash_payload(
            {
                field.name: getattr(row, field.name)
                for field in row._meta.concrete_fields
                if not field.primary_key
            }
        )

    # ---------- check ----------

    def _handle_check(self) -> None:
        """Refuse what ``sync`` refuses before it writes, and report every refusal, not the first."""
        refused = False
        for refusal in InstalledSources().refusals():
            refused = True
            errors, summary = _worded(refusal)
            for error in errors or [summary]:
                self.stderr.write(self.style.ERROR(error))
        if refused:
            raise CommandError("Schema check failed.")
        self.stdout.write(self.style.SUCCESS("OK"))

    # ---------- build-zed ----------

    def _handle_build_zed(self, options: dict[str, Any]) -> None:
        """Emit a byte-deterministic ``effective.zed``.

        Every package's ``permissions.zed`` is parsed to AST. Definitions,
        relations, permissions, caveats and allowed-subject unions are sorted
        alphabetically. Permission expressions are re-emitted with explicit
        parentheses around every binary op (per CLAUDE.md § 7). Source
        comments and ``// @rebac_*`` header metadata are dropped — they are
        not part of the schema. The header records a content hash computed
        over the body so any drift surfaces immediately.

        Per CLAUDE.md § 6 / docs/ARCHITECTURE.md § Determinism:
        no timestamps, no random, no insertion-order dependence.
        """
        from ... import __version__
        from ...conf import app_settings as conf_app_settings

        out_path = options.get("out")
        if out_path is None:
            base_dir = conf_app_settings.REBAC_SCHEMA_DIR or Path.cwd() / "rebac"
            base_dir = Path(base_dir)
            base_dir.mkdir(parents=True, exist_ok=True)
            out_path = base_dir / "effective.zed"
        else:
            out_path = Path(out_path)

        # Collect AST from every package, dropping per-source comments / headers.
        # Validate the combined language before emitting the deployable schema.
        installed = InstalledSources(sorted(apps.get_app_configs(), key=lambda a: a.name))
        refusal = next(installed.refusals(), None)
        if refusal is not None:
            errors, summary = _worded(refusal)
            raise CommandError("\n".join([summary, *errors])) from refusal.cause
        schemas = [source.schema for source in installed.sources]
        all_definitions = [definition for schema in schemas for definition in schema.definitions]
        all_caveats = [caveat for schema in schemas for caveat in schema.caveats]
        has_expiration = any(
            "use expiration" in schema.directives
            or any(
                relation.with_expiration
                for definition in schema.definitions
                for relation in definition.relations
            )
            for schema in schemas
        )

        expiration_directive = "use expiration\n" if has_expiration else ""
        body = (
            "\n"
            + expiration_directive
            + render_zed(
                Schema(definitions=all_definitions, caveats=all_caveats),
                include_backing=False,
            )
        )
        content_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()

        # Three-line header in fixed order; trailing newline guaranteed by `body`.
        output = (
            f"// Generated by django-zed-rebac {__version__}\n"
            f"// content_hash: {content_hash}\n"
            f"use typechecking\n"
            f"{body}"
        )
        # Force LF line endings unconditionally — `write_text` with `newline=""`
        # disables the platform-default translation.
        out_path.write_text(output, encoding="utf-8", newline="")
        self.stdout.write(self.style.SUCCESS(f"Wrote {out_path}"))

    # ---------- migrate-storage ----------

    def _handle_migrate_storage(self, options: dict[str, Any]) -> None:
        """Copy into an empty destination, or replace it atomically and verify exact parity."""
        from django.db import router, transaction

        from ..._storage import tables
        from ...conf import app_settings
        from ...models import RebacResource, active_relationship_model

        dst = options["dst"]
        src = options["src"] or ("registry" if dst == "denormalized" else "denormalized")
        if src == dst:
            raise CommandError("--from and --to must differ")
        batch = options["batch"]
        if batch is None:
            batch = app_settings.REBAC_LOCAL_BACKEND_REGISTRY_BATCH_SIZE
        if batch <= 0:
            raise CommandError("--batch must be positive")
        using = options.get("database") or router.db_for_write(active_relationship_model())
        dst_model, src_model = tables(dst)
        with transaction.atomic(using=using):
            src_count = src_model.objects.using(using).count()
            destination = dst_model.objects.using(using)
            dst_count_before = destination.count()
            self.stdout.write(
                f"migrate-storage {src} -> {dst} on {using}: "
                f"src={src_count} dst_before={dst_count_before}"
            )
            if src_count == 0 and dst_count_before:
                raise CommandError(
                    f"Source {src} on {using!r} is empty; refusing to empty the destination. "
                    f"If intended, clear it with `{dst_model.__name__}.objects.using({using!r})"
                    ".all().delete()` (import from rebac.models)."
                )
            if dst_count_before and not options["replace"]:
                raise CommandError(
                    f"Destination {dst} on {using!r} is non-empty. Stop relationship writes and "
                    "use --replace to delete its rows and copy the source in one transaction. "
                    "Keep writes stopped until all processes use the new setting."
                )
            if options["dry_run"]:
                self.stdout.write("--dry-run: no writes performed")
                return
            if options["replace"]:
                destination.all().delete()
            if dst == "registry":
                self._copy_to_registry(src_model, dst_model, RebacResource, batch, using)
            else:
                self._copy_to_denormalized(src_model, dst_model, batch, using)
            dst_count_after = destination.count()
            if dst_count_after != src_count:
                raise CommandError(
                    f"parity: destination has {dst_count_after} rows but source had {src_count}; "
                    "the complete copy is rolled back. Stop concurrent writes before retrying."
                )
        self.stdout.write(f"migrate-storage done: dst_after={dst_count_after} (src={src_count})")
        self.stdout.write(
            "Keep relationship writes stopped until all processes use the new setting. "
            "After verifying the cutover, back up and clear only the inactive table's rows."
        )

    def _copy_to_registry(
        self,
        src_model: Any,
        dst_model: Any,
        resource_model: type[RebacResource],
        batch: int,
        using: str,
    ) -> None:
        """Stream both tuple and identity writes on the copy owner's transaction/alias."""
        total = 0
        qs = src_model.objects.using(using).order_by("pk")
        offset = 0
        while rows := list(qs[offset : offset + batch]):
            pairs = [
                pair
                for row in rows
                for pair in (
                    (row.resource_type, row.resource_id),
                    (row.subject_type, row.subject_id),
                )
            ]
            pk_map = resource_model.upsert_refs_bulk(pairs, using=using)
            dst_model.objects.using(using).bulk_create(
                [
                    dst_model(
                        resource_fk_id=pk_map[(row.resource_type, row.resource_id)],
                        relation=row.relation,
                        subject_fk_id=pk_map[(row.subject_type, row.subject_id)],
                        optional_subject_relation=row.optional_subject_relation,
                        caveat_name=row.caveat_name,
                        caveat_context=row.caveat_context,
                        expires_at=row.expires_at,
                        written_at_xid=row.written_at_xid,
                    )
                    for row in rows
                ]
            )
            total += len(rows)
            offset += batch
            self.stdout.write(f"  copied {total}/...")
        self.stdout.write(f"  total: {total} rows")

    def _copy_to_denormalized(self, src_model: Any, dst_model: Any, batch: int, using: str) -> None:
        """Project registry endpoints into the copy owner's transaction/alias."""
        total = 0
        qs = (
            src_model.objects.using(using)
            .select_related("resource_fk", "subject_fk")
            .order_by("pk")
        )
        offset = 0
        while rows := list(qs[offset : offset + batch]):
            dst_model.objects.using(using).bulk_create(
                [
                    dst_model(
                        resource_type=row.resource_fk.resource_type,
                        resource_id=row.resource_fk.resource_id,
                        relation=row.relation,
                        subject_type=row.subject_fk.resource_type,
                        subject_id=row.subject_fk.resource_id,
                        optional_subject_relation=row.optional_subject_relation,
                        caveat_name=row.caveat_name,
                        caveat_context=row.caveat_context,
                        expires_at=row.expires_at,
                        written_at_xid=row.written_at_xid,
                    )
                    for row in rows
                ]
            )
            total += len(rows)
            offset += batch
            self.stdout.write(f"  copied {total}/...")
        self.stdout.write(f"  total: {total} rows")

    # ---------- explain ----------

    def _handle_explain(self, options: dict[str, Any]) -> None:
        target = options["target"]
        if "." not in target:
            raise CommandError("explain target must be <type>.<perm>")
        rt, perm = target.rsplit(".", 1)
        from ...backends import backend
        from ...schema.rendering import _render_expr

        schema = backend().schema()
        definition = schema.get_definition(rt)
        if definition is None:
            raise CommandError(f"No definition: {rt}")
        permission = schema.get_permission(rt, perm)
        if permission is None:
            raise CommandError(f"No permission {perm!r} on {rt}")
        self.stdout.write(f"{rt}#{perm} = {_render_expr(permission.expression)}")
