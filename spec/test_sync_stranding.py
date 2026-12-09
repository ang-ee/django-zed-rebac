"""Sync decides override strandings on its actual, rollback-safe write."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from io import StringIO
from threading import Event

import grpc
import pytest
from authzed.api import v1
from django.apps import apps
from django.core import checks
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, connections, models, transaction

from rebac import (
    ObjectRef,
    RelationshipTuple,
    SubjectRef,
    backend,
    delete_relationships,
    schema_changes,
    write_relationships,
)
from rebac.backends import reset_backend
from rebac.errors import SchemaError
from rebac.models import (
    PackageManagedRecord,
    SchemaCaveat,
    SchemaOverride,
    SchemaPermission,
    SchemaRelation,
)
from rebac.types import RelationshipFilter
from spec.scenarios.data import Fact, Subject
from spec.surfaces.spicedb import SpiceDB

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.contract(
        "SCHEMA.sync-override-preflight", "WRITE.override-stale", "SCHEMA.sync-check"
    ),
]
U = SubjectRef.of("auth/user", "1")
DOC = """definition spec/doc {
    relation viewer: auth/user
    relation blocked: auth/user
    permission read = viewer
}"""
CAVEAT = "caveat gate(flag bool) { flag }\n"


@pytest.fixture(autouse=True)
def reset_policy():
    reset_backend()
    yield
    reset_backend()


def sources(monkeypatch, tmp_path, **texts):
    paths = {}
    for label, text in texts.items():
        path = tmp_path / f"{label}.zed"
        path.write_text(text)
        monkeypatch.setattr(apps.get_app_config(label), "rebac_schema", str(path), raising=False)
        paths[label] = path
    return paths


def sync(**options):
    out = StringIO()
    call_command("rebac", "sync", stdout=out, stderr=out, **options)
    return out.getvalue()


def stored_state():
    # Observe all durable effects through Django's public model/query APIs.
    names = (
        "SchemaDefinition",
        "SchemaRelation",
        "SchemaPermission",
        "SchemaCaveat",
        "SchemaOverride",
        "PackageManagedRecord",
        "SchemaGeneration",
        "PermissionAuditEvent",
        "Relationship",
        "RelationshipRegistry",
        "RebacResource",
    )
    return {
        name: list(apps.get_model("rebac", name).objects.order_by("pk").values()) for name in names
    }


def restricted_doc():
    target = SchemaPermission.objects.get(definition__resource_type="spec/doc", name="read")
    override = SchemaOverride.objects.create(
        kind="disable", target=target, expression="blocked", reason="deny"
    )
    write_relationships(
        [
            RelationshipTuple(ObjectRef("spec/doc", "1"), relation, U)
            for relation in ("viewer", "blocked")
        ]
    )
    return target, override


def allowed():
    reset_backend()
    return (
        backend()
        .check_access(subject=U, action="read", resource=ObjectRef("spec/doc", "1"))
        .allowed
    )


def move_sources(monkeypatch, tmp_path):
    paths = sources(
        monkeypatch,
        tmp_path,
        auth="definition auth/user {}\n" + CAVEAT + DOC,
        spec_app="definition spec/folder {}",
    )
    sync()
    target, override = restricted_doc()
    caveat = SchemaCaveat.objects.get(name="gate")
    recaveat = SchemaOverride.objects.create(
        kind="recaveat", target=caveat, expression="false", reason="restrict"
    )
    assert not allowed()
    paths["auth"].write_text("definition auth/user {}")
    paths["spec_app"].write_text("definition spec/folder {}\n" + CAVEAT + DOC)
    return target, override, caveat, recaveat


def assert_move_preserved(target, override, caveat, recaveat):
    assert (
        SchemaPermission.objects.get(definition__resource_type="spec/doc", name="read").pk
        == target.pk
    )
    assert SchemaCaveat.objects.get(name="gate").pk == caveat.pk
    override.refresh_from_db()
    recaveat.refresh_from_db()
    assert override.target_pk == target.pk and recaveat.target_pk == caveat.pk
    assert (
        PackageManagedRecord.objects.get(external_id="permission:spec/doc#read").package
        == "spec.app"
    )
    assert PackageManagedRecord.objects.get(external_id="caveat:gate").package == "spec.app"
    assert not allowed()


def test_force_package_move_preserves_override_targets(monkeypatch, tmp_path):
    rows = move_sources(monkeypatch, tmp_path)
    before = stored_state()
    with pytest.raises(CommandError, match="Schema drift"):
        sync(check=True, force_overwrite=True)
    assert stored_state() == before

    out = sync(force_overwrite=True, yes=True)
    assert "rebac.W010: Override" not in out
    assert_move_preserved(*rows)
    sync(check=True)


def test_selected_package_transfer_keeps_restriction(monkeypatch, tmp_path):
    rows = move_sources(monkeypatch, tmp_path)
    before = stored_state()
    with pytest.raises(CommandError, match="Schema drift"):
        sync(check=True, prune_stale=True, package="django.contrib.auth")
    assert stored_state() == before
    sync(prune_stale=True, package="django.contrib.auth", yes=True)
    assert_move_preserved(*rows)
    sync(prune_stale=True, yes=True)


def test_cross_type_target_rename_refuses_and_rolls_back(monkeypatch, tmp_path):
    folder = (
        "definition spec/folder { relation blocked: auth/user permission is_blocked = blocked }"
    )
    doc = "definition spec/doc { relation viewer: auth/user relation parent: spec/folder permission read = viewer }"
    paths = sources(monkeypatch, tmp_path, spec_app="definition auth/user {}\n" + folder + doc)
    sync()
    target = SchemaPermission.objects.get(definition__resource_type="spec/doc", name="read")
    override = SchemaOverride.objects.create(
        kind="disable", target=target, expression="parent->is_blocked", reason="deny via parent"
    )
    write_relationships(
        [
            RelationshipTuple(ObjectRef("spec/doc", "1"), "viewer", U),
            RelationshipTuple(
                ObjectRef("spec/doc", "1"), "parent", SubjectRef.of("spec/folder", "1")
            ),
            RelationshipTuple(ObjectRef("spec/folder", "1"), "blocked", U),
        ]
    )
    assert not allowed()
    paths["spec_app"].write_text(
        "definition auth/user {}\n" + folder.replace("is_blocked", "blocked_now") + doc
    )
    before = stored_state()
    reasons = []
    for options in ({"check": True}, {}, {"prune_stale": True, "yes": True}):
        out = StringIO()
        with pytest.raises(CommandError, match="newly strand restrictive") as exc:
            call_command("rebac", "sync", stdout=out, stderr=out, **options)
        reasons.append(str(exc.value))
        assert f"{override.pk}: spec/folder#is_blocked" in str(exc.value)
        assert "rebac.W010: Override" not in out.getvalue()
        assert "Sync complete." not in out.getvalue()
        assert stored_state() == before
        assert not allowed()
    assert len(set(reasons)) == 1
    sync(allow_stale_overrides=True)
    assert allowed()
    assert not any(
        issue.id == "rebac.W010"
        for issue in checks.run_checks(tags=["rebac"], databases=["default"])
    )


def test_already_stale_overrides_never_block_provisioning(monkeypatch, tmp_path):
    paths = sources(monkeypatch, tmp_path, spec_app="definition auth/user {}\n" + DOC)
    sync()
    target = SchemaPermission.objects.get(definition__resource_type="spec/doc", name="read")
    SchemaOverride.objects.create(
        kind="disable", target=target, expression="blocked", reason="deny"
    )
    paths["spec_app"].write_text(
        "definition auth/user {}\n" + DOC.replace("    relation blocked: auth/user\n", "")
    )
    sync(allow_stale_overrides=True)
    for options in (
        {"check": True},
        {},
        {"yes": True},
        {"prune_stale": True, "yes": True},
        {"prune_stale": True, "check": True},
    ):
        out = sync(**options)
        assert "Already-stale overrides before sync: 1." in out
        assert "rebac.W010: Override" not in out


@pytest.mark.parametrize("kind", ["disable", "recaveat"])
@pytest.mark.parametrize("expired", [False, True])
def test_deleted_targets_and_expiration(monkeypatch, tmp_path, kind, expired):
    paths = sources(monkeypatch, tmp_path, spec_app="definition auth/user {}\n" + CAVEAT + DOC)
    sync()
    target = (
        SchemaCaveat.objects.get(name="gate")
        if kind == "recaveat"
        else SchemaPermission.objects.get(definition__resource_type="spec/doc", name="read")
    )
    override = SchemaOverride.objects.create(
        kind=kind,
        target=target,
        expression="false" if kind == "recaveat" else "blocked",
        reason="restriction",
        expires_at=datetime(2000 if expired else 2099, 1, 1, tzinfo=UTC),
    )
    paths["spec_app"].write_text(
        "definition auth/user {}\n" + DOC.replace("    permission read = viewer\n", "")
    )
    before = stored_state()
    for check in (True, False):
        out = StringIO()
        with pytest.raises(CommandError, match="newly strand restrictive"):
            call_command(
                "rebac", "sync", check=check, force_overwrite=True, yes=True, stdout=out, stderr=out
            )
        assert str(override.pk) in out.getvalue() or expired
        assert stored_state() == before
        if expired:
            assert "rebac.W010: Override" not in out.getvalue()
    sync(force_overwrite=True, yes=True, allow_stale_overrides=True)
    warnings = [
        issue
        for issue in checks.run_checks(tags=["rebac"], databases=["default"])
        if issue.id == "rebac.W010"
    ]
    assert bool(warnings) == (not expired)
    sync(prune_stale=True, yes=True)


def test_missing_generation_row_is_created_before_trial_and_rolled_back(monkeypatch, tmp_path):
    paths = sources(monkeypatch, tmp_path, spec_app="definition auth/user {}\n" + DOC)
    sync()
    generation = apps.get_model("rebac", "SchemaGeneration")
    generation.objects.all().delete()
    paths["spec_app"].write_text(
        "definition auth/user {}\n" + DOC.replace("viewer\n}", "blocked\n}")
    )
    before = stored_state()
    mutations = []

    def observe(execute, sql, params, many, context):
        if sql.lstrip().split()[0] in {"INSERT", "UPDATE", "DELETE"}:
            mutations.append(sql)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(observe), pytest.raises(CommandError, match="Schema drift"):
        sync(check=True)
    assert mutations and generation._meta.db_table in mutations[0]
    assert mutations[0].startswith("INSERT")
    assert stored_state() == before
    sync()
    assert generation.objects.get(pk=1).revision


def test_missing_generation_row_serializes_check_and_writer(monkeypatch, tmp_path):
    if not connection.features.has_select_for_update:
        pytest.skip("Concurrent row-lock ownership requires PostgreSQL")
    sources(monkeypatch, tmp_path, spec_app="definition auth/user {}\n" + DOC)
    sync()
    generation = apps.get_model("rebac", "SchemaGeneration")
    generation.objects.all().delete()
    locked, competing, release = Event(), Event(), Event()

    def trial():
        db = connections["default"]

        def pause(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            if sql.startswith("INSERT") and generation._meta.db_table in sql:
                locked.set()
                assert release.wait(15)
            return result

        try:
            with db.execute_wrapper(pause):
                sync(check=True)
        finally:
            db.close()

    def writer():
        db = connections["default"]

        def attempting(execute, sql, params, many, context):
            if sql.startswith("INSERT") and generation._meta.db_table in sql:
                competing.set()
            return execute(sql, params, many, context)

        try:
            with db.execute_wrapper(attempting):
                SchemaPermission.objects.filter(
                    definition__resource_type="spec/doc", name="read"
                ).update(expression="viewer + viewer")
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(trial)
        try:
            assert locked.wait(15)
            second = pool.submit(writer)
            assert competing.wait(15)
            with pytest.raises(TimeoutError):
                second.result(timeout=0.2)
        finally:
            release.set()
        first.result(timeout=15)
        second.result(timeout=15)
    assert generation.objects.get(pk=1).revision
    assert (
        SchemaPermission.objects.get(definition__resource_type="spec/doc", name="read").expression
        == "viewer + viewer"
    )


def test_sync_savepoint_stays_inside_manually_managed_transaction(monkeypatch, tmp_path):
    from django.db import transaction

    paths = sources(monkeypatch, tmp_path, spec_app="definition auth/user {}\n" + DOC)
    sync()
    before = stored_state()
    paths["spec_app"].write_text(
        "definition auth/user {}\n" + DOC.replace("viewer\n}", "blocked\n}")
    )
    transaction.set_autocommit(False)
    try:
        sync()
        assert (
            SchemaPermission.objects.get(
                definition__resource_type="spec/doc", name="read"
            ).expression
            == "blocked"
        )
        transaction.rollback()
    finally:
        transaction.set_autocommit(True)
    assert stored_state() == before


def arrow_policy(*, partial=True, named=False):
    subjects = "spec/folder | spec/project" if partial else "spec/folder"
    names = (
        "permission indirect = parent->is_blocked permission parent_blocked = indirect"
        if named
        else ""
    )
    return f"""
        definition auth/user {{}}
        definition spec/folder {{
            relation blocked: auth/user
            permission is_blocked = blocked
        }}
        definition spec/project {{ relation member: auth/user }}
        definition spec/doc {{
            relation viewer: auth/user
            relation parent: {subjects}
            permission read = viewer
            {names}
        }}
    """


def restrict_parent(kind="disable", *, named=False):
    target = SchemaPermission.objects.get(definition__resource_type="spec/doc", name="read")
    row = SchemaOverride.objects.create(
        kind=kind,
        target=target,
        expression="parent_blocked" if named else "parent->is_blocked",
        reason="restrict through parent",
    )
    facts = [
        RelationshipTuple(ObjectRef("spec/doc", "1"), "viewer", U),
        RelationshipTuple(ObjectRef("spec/doc", "1"), "parent", SubjectRef.of("spec/folder", "1")),
    ]
    if kind == "disable":
        facts.append(RelationshipTuple(ObjectRef("spec/folder", "1"), "blocked", U))
    write_relationships(facts)
    return row


@pytest.mark.parametrize("kind", ["disable", "tighten"])
def test_partial_arrow_override_keeps_resolving_restrictions(monkeypatch, tmp_path, kind):
    sources(monkeypatch, tmp_path, spec_app=arrow_policy())
    sync()
    restrict_parent(kind)
    assert not allowed()
    assert not any(
        issue.id == "rebac.W010"
        for issue in checks.run_checks(tags=["rebac"], databases=["default"])
    )
    # Missing targets are empty, not an excuse to drop the whole override.
    write_relationships(
        [
            RelationshipTuple(ObjectRef("spec/doc", "2"), "viewer", U),
            RelationshipTuple(
                ObjectRef("spec/doc", "2"), "parent", SubjectRef.of("spec/project", "1")
            ),
        ]
    )
    assert backend().check_access(
        subject=U, action="read", resource=ObjectRef("spec/doc", "2")
    ).allowed == (kind == "disable")


def test_adding_missing_arrow_type_is_not_a_stranding(monkeypatch, tmp_path):
    paths = sources(monkeypatch, tmp_path, spec_app=arrow_policy(partial=False))
    sync()
    restrict_parent()
    assert not allowed()
    paths["spec_app"].write_text(arrow_policy())
    before = stored_state()
    with pytest.raises(CommandError, match="Schema drift"):
        sync(check=True)
    assert stored_state() == before
    assert "rebac.W010" not in sync()
    assert not allowed()


def test_named_permission_reach_refuses_target_rename(monkeypatch, tmp_path):
    text = arrow_policy(named=True)
    paths = sources(monkeypatch, tmp_path, spec_app=text)
    sync()
    override = restrict_parent(named=True)
    assert not allowed()
    paths["spec_app"].write_text(text.replace("permission is_blocked", "permission blocked_now"))
    before = stored_state()
    for options in ({"check": True}, {}, {"prune_stale": True, "yes": True}):
        out = StringIO()
        with pytest.raises(CommandError, match=f"{override.pk}: spec/folder#is_blocked"):
            call_command("rebac", "sync", stdout=out, stderr=out, **options)
        assert "rebac.W010" not in out.getvalue()
        assert stored_state() == before
        assert not allowed()
    sync(allow_stale_overrides=True)
    assert allowed()
    sync(prune_stale=True, yes=True)


def test_corrupt_backing_repair_keeps_existing_stale_history(monkeypatch, tmp_path):
    text = "definition auth/user {}\n" + DOC
    paths = sources(monkeypatch, tmp_path, spec_app=text)
    sync()
    target = SchemaPermission.objects.get(definition__resource_type="spec/doc", name="read")
    SchemaOverride.objects.create(
        kind="disable", target=target, expression="blocked", reason="deny"
    )
    paths["spec_app"].write_text(text.replace("    relation blocked: auth/user\n", ""))
    sync(allow_stale_overrides=True)
    # Emulate corrupt historical data through Django's plain, unowned queryset.
    models.QuerySet(model=SchemaRelation, using="default").filter(name="viewer").update(
        backing={"bogus": 1}
    )
    before = stored_state()
    with pytest.raises(CommandError, match="Schema drift"):
        sync(check=True, force_overwrite=True, prune_stale=True)
    assert stored_state() == before
    out = sync(force_overwrite=True, prune_stale=True, yes=True)
    assert "Already-stale overrides before sync: 1." in out
    assert "rebac.W010: Override" not in out
    assert SchemaRelation.objects.get(name="viewer").backing is None


def test_already_stale_override_cannot_lose_another_present_name(monkeypatch, tmp_path):
    text = "definition auth/user {}\n" + DOC
    paths = sources(monkeypatch, tmp_path, spec_app=text)
    sync()
    target = SchemaPermission.objects.get(definition__resource_type="spec/doc", name="read")
    override = SchemaOverride.objects.create(
        kind="disable", target=target, expression="blocked", reason="deny"
    )
    paths["spec_app"].write_text(text.replace("    relation blocked: auth/user\n", ""))
    sync(allow_stale_overrides=True)
    paths["spec_app"].write_text(text.replace("    permission read = viewer\n", ""))
    before = stored_state()
    for options in ({"check": True}, {}):
        with pytest.raises(CommandError, match=f"{override.pk}: spec/doc#read"):
            sync(**options)
        assert stored_state() == before
    sync(allow_stale_overrides=True)
    warnings = [
        issue
        for issue in checks.run_checks(tags=["rebac"], databases=["default"])
        if issue.id == "rebac.W010"
    ]
    assert len(warnings) == 1 and "missing target row" in warnings[0].msg


@pytest.mark.parametrize("writer", ["queryset", "save", "group"])
def test_policy_owner_guards_transitive_restriction_reach(monkeypatch, tmp_path, writer):
    sources(monkeypatch, tmp_path, spec_app=arrow_policy(named=True))
    sync()
    override = restrict_parent(named=True)
    before = stored_state()
    with pytest.raises(SchemaError, match=f"{override.pk}: spec/folder#is_blocked"):
        row = SchemaPermission.objects.get(
            definition__resource_type="spec/folder", name="is_blocked"
        )
        if writer == "queryset":
            SchemaPermission.objects.filter(pk=row.pk).delete()
        elif writer == "save":
            row.name = "blocked_now"
            row.save()
        else:
            with schema_changes():
                SchemaPermission.objects.filter(pk=row.pk).update(name="blocked_now")
    assert stored_state() == before
    assert not allowed()
    # A grouped repair may temporarily remove a reached name, then restore it.
    with schema_changes():
        relation = SchemaRelation.objects.get(
            definition__resource_type="spec/folder", name="blocked"
        )
        definition = relation.definition
        relation.delete()
        SchemaRelation.objects.create(
            definition=definition, name="blocked", allowed_subjects=[{"type": "auth/user"}]
        )
    assert not allowed()


@pytest.mark.parametrize("operation", ["check", "refusal", "owner_refusal"])
def test_trial_leaves_manual_transaction_usable(monkeypatch, tmp_path, operation):
    paths = sources(monkeypatch, tmp_path, spec_app=arrow_policy(named=True))
    sync()
    restrict_parent(named=True)
    before = stored_state()
    if operation == "check":
        paths["spec_app"].write_text(
            arrow_policy(named=True).replace("read = viewer", "read = viewer + viewer")
        )
    else:
        paths["spec_app"].write_text(
            arrow_policy(named=True).replace("permission is_blocked", "permission blocked_now")
        )
    transaction.set_autocommit(False)
    try:
        # Begin the caller's physical transaction with a plain Django INSERT,
        # before any API opens a savepoint (SQLite otherwise defers BEGIN).
        user_model = apps.get_model("auth", "User")
        caller = user_model.objects.create(username="manual-transaction")
        write_relationships([RelationshipTuple(ObjectRef("spec/doc", "99"), "viewer", U)])
        caller_state = stored_state()
        with pytest.raises(SchemaError if operation == "owner_refusal" else CommandError):
            if operation == "owner_refusal":
                SchemaPermission.objects.filter(
                    definition__resource_type="spec/folder", name="is_blocked"
                ).delete()
            else:
                sync(check=operation == "check")
        assert stored_state() == caller_state  # Also proves queries remain usable.
        assert (
            backend()
            .check_access(subject=U, action="read", resource=ObjectRef("spec/doc", "99"))
            .allowed
        )
    finally:
        transaction.rollback()
        transaction.set_autocommit(True)
    assert stored_state() == before
    assert not user_model.objects.filter(pk=caller.pk).exists()


@pytest.mark.parametrize("missing", ["target", "local"])
@pytest.mark.parametrize("writer", ["create", "save", "update", "bulk_create", "bulk_update"])
def test_override_activation_uses_loader_applicability(monkeypatch, tmp_path, missing, writer):
    text = "definition auth/user {}\n" + DOC
    paths = sources(monkeypatch, tmp_path, spec_app=text)
    sync()
    target = SchemaPermission.objects.get(definition__resource_type="spec/doc", name="read")
    expired = SchemaOverride.objects.create(
        kind="disable",
        target=target,
        expression="blocked",
        reason="deny",
        expires_at=datetime(2000, 1, 1, tzinfo=UTC),
    )
    remove = (
        "    permission read = viewer\n"
        if missing == "target"
        else "    relation blocked: auth/user\n"
    )
    paths["spec_app"].write_text(text.replace(remove, ""))
    sync(allow_stale_overrides=True)
    before = stored_state()
    with pytest.raises(SchemaError, match=r"missing target row|undefined"):
        if writer == "create":
            SchemaOverride.objects.create(
                kind="tighten", target=target, expression="blocked", reason="deny"
            )
        elif writer == "bulk_create":
            SchemaOverride.objects.bulk_create(
                [SchemaOverride(kind="disable", target=target, expression="blocked", reason="deny")]
            )
        elif writer == "update":
            SchemaOverride.objects.filter(pk=expired.pk).update(expires_at=None)
        else:
            expired.expires_at = None
            if writer == "bulk_update":
                SchemaOverride.objects.bulk_update([expired], ["expires_at"])
            else:
                expired.save()
    assert stored_state() == before


@pytest.mark.parametrize("change", ["rename", "remove", "redefine"])
def test_policy_reach_loss_even_when_old_rows_remain(monkeypatch, tmp_path, change):
    text = """definition auth/user {}
    definition spec/doc {
        relation viewer: auth/user
        relation blocked: auth/user
        permission read = viewer
        permission ok_viewer = viewer - blocked
    }"""
    paths = sources(monkeypatch, tmp_path, spec_app=text)
    sync()
    target = SchemaPermission.objects.get(name="read")
    kind = "disable" if change == "redefine" else "tighten"
    expression = "blocked" if change == "redefine" else "ok_viewer"
    if change == "redefine":
        text = text.replace("viewer - blocked", "blocked")
        paths["spec_app"].write_text(text)
        sync()
        expression = "ok_viewer"
    override = SchemaOverride.objects.create(
        kind=kind, target=target, expression=expression, reason="deny"
    )
    write_relationships(
        [RelationshipTuple(ObjectRef("spec/doc", "1"), r, U) for r in ("viewer", "blocked")]
    )
    assert not allowed()
    if change == "rename":
        updated = text.replace("blocked", "blocked_v2")
    elif change == "remove":
        updated = text.replace("relation blocked: auth/user", "").replace(
            "viewer - blocked", "viewer"
        )
    else:
        updated = text.replace("ok_viewer = blocked", "ok_viewer = nil")
    paths["spec_app"].write_text(updated)
    before = stored_state()
    for options in ({"check": True}, {}):
        with pytest.raises(CommandError, match=f"{override.pk}: spec/doc#blocked") as exc:
            sync(**options)
        assert "--allow-stale-overrides" in str(exc.value)
        assert "schema_changes(" not in str(exc.value)
        assert stored_state() == before
        assert not allowed()
    sync(allow_stale_overrides=True)
    assert SchemaRelation.objects.filter(name="blocked").exists()
    assert allowed()


def test_expired_restriction_keeps_its_policy_reach(monkeypatch, tmp_path):
    text = arrow_policy(named=True)
    paths = sources(monkeypatch, tmp_path, spec_app=text)
    sync()
    override = restrict_parent(named=True)
    override.expires_at = datetime(2000, 1, 1, tzinfo=UTC)
    override.save()
    paths["spec_app"].write_text(text.replace("permission is_blocked", "permission blocked_now"))
    before = stored_state()
    with pytest.raises(CommandError, match=f"{override.pk}: spec/folder#is_blocked"):
        sync()
    assert stored_state() == before
    override.expires_at = None
    override.save()
    assert not allowed()
    override.delete()
    sync()


def test_schema_changes_confirmation_and_composed_dependencies(monkeypatch, tmp_path):
    sources(monkeypatch, tmp_path, spec_app=arrow_policy(named=True))
    sync()
    target = SchemaPermission.objects.get(
        definition__resource_type="spec/doc", name="parent_blocked"
    )
    extension = SchemaOverride.objects.create(
        kind="extend", target=target, expression="viewer", reason="dependency"
    )
    restrict_parent(named=True)
    before = stored_state()
    # The dependency is introduced by composition, not the baseline expression.
    with pytest.raises(SchemaError, match=r"schema_changes\(allow_stale_overrides=True\)") as exc:
        extension.expression = "nil"
        extension.save()
    assert "--allow-stale-overrides" not in str(exc.value)
    assert stored_state() == before
    with schema_changes(allow_stale_overrides=True):
        extension.save()


@pytest.mark.parametrize("operation", ["delete", "expire", "repair"])
def test_corrupt_subjects_allow_override_release_or_confirmed_repair(
    monkeypatch, tmp_path, operation
):
    sources(monkeypatch, tmp_path, spec_app=arrow_policy(named=True))
    sync()
    override = restrict_parent(named=True)
    models.QuerySet(model=SchemaRelation, using="default").filter(name="parent").update(
        allowed_subjects="bogus"
    )
    with pytest.raises(SchemaError, match="invalid stored allowed_subjects"):
        allowed()
    if operation == "delete":
        override.delete()
    elif operation == "expire":
        override.expires_at = datetime(2000, 1, 1, tzinfo=UTC)
        override.save()
    else:
        before = stored_state()
        with pytest.raises(CommandError, match="Cannot inspect restriction reach"):
            sync(force_overwrite=True, yes=True)
        assert stored_state() == before
        out = sync(force_overwrite=True, yes=True, allow_stale_overrides=True)
        assert "Confirmed uninspectable reach" in out
        assert not allowed()


@pytest.mark.contract("SCHEMA.subject-type-removal")
@pytest.mark.parametrize("form", ["plain", "set", "wildcard", "caveat"])
@pytest.mark.parametrize("override", [False, True])
def test_subject_shape_removal_matches_spicedb(
    monkeypatch, tmp_path, oracle_channel, form, override
):
    if form == "plain":
        text = arrow_policy(named=True)
        old = "relation parent: spec/folder | spec/project"
        new = "relation parent: spec/project"
        relation, shape, subject = "parent", "spec/folder", Subject("spec/folder", "1")
        expression = "parent_blocked"
        fact = Fact("spec/doc", "1", relation, subject)
        extra = [Fact("spec/folder", "1", "blocked", Subject("auth/user", "1"))]
    else:
        shape, subject = {
            "set": ("spec/team#member", Subject("spec/team", "1", "member")),
            "wildcard": ("auth/user:*", Subject("auth/user", "*")),
            "caveat": ("auth/user with gate", Subject("auth/user", "1")),
        }[form]
        relation = expression = "blocked"
        old = f"relation blocked: auth/user | {shape}"
        new = "relation blocked: auth/user"
        text = f"""definition auth/user {{}}
        definition spec/team {{ relation member: auth/user }}
        caveat gate(flag bool) {{ flag }}
        definition spec/doc {{ relation viewer: auth/user {old} permission read = viewer }}"""
        fact = Fact(
            "spec/doc",
            "1",
            relation,
            subject,
            "gate" if form == "caveat" else "",
            (("flag", True),) if form == "caveat" else (),
        )
        extra = (
            [Fact("spec/team", "1", "member", Subject("auth/user", "1"))] if form == "set" else []
        )
    # SpiceDB requires statement boundaries even where the local parser accepts
    # adjacent declarations. This is test-authored text shared by both engines.
    text = text.replace("}", "\n}").replace("{", "{\n")
    text = text.replace(" permission ", "\npermission ").replace(" relation ", "\nrelation ")
    oracle_text = text.replace(
        "permission read = viewer", f"permission read = viewer - {expression}"
    )
    source_text = text if override else oracle_text
    paths = sources(monkeypatch, tmp_path, spec_app=source_text)
    sync()
    if override:
        target = SchemaPermission.objects.get(definition__resource_type="spec/doc", name="read")
        SchemaOverride.objects.create(
            kind="disable", target=target, expression=expression, reason="deny"
        )
    facts = [Fact("spec/doc", "1", "viewer", Subject("auth/user", "1")), fact, *extra]
    oracle = SpiceDB(oracle_channel)
    oracle.schema.WriteSchema(v1.WriteSchemaRequest(schema=oracle_text), **oracle.rpc)
    oracle.write(facts)
    write_relationships(
        [
            RelationshipTuple(
                ObjectRef(f.type, f.id),
                f.relation,
                SubjectRef.of(f.subject.type, f.subject.id, f.subject.relation),
                caveat_name=f.caveat,
                caveat_context=dict(f.context),
            )
            for f in facts
        ]
    )
    assert not allowed()
    assert not oracle.check(Subject("auth/user", "1"), "read", "spec/doc", "1")
    changed = oracle_text.replace(old, new)
    with pytest.raises(grpc.RpcError) as exc:
        oracle.schema.WriteSchema(v1.WriteSchemaRequest(schema=changed), **oracle.rpc)
    assert exc.value.code() in {
        grpc.StatusCode.INVALID_ARGUMENT,
        grpc.StatusCode.FAILED_PRECONDITION,
    }
    assert "cannot remove allowed type" in exc.value.details()
    paths["spec_app"].write_text(source_text.replace(old, new))
    before = stored_state()
    for options in (
        {"check": True},
        {},
        {"allow_stale_overrides": True},
        {"force_overwrite": True, "yes": True, "allow_stale_overrides": True},
    ):
        with pytest.raises(CommandError, match="Cannot remove allowed type") as exc:
            sync(**options)
        message = str(exc.value)
        assert f"spec/doc#{relation}" in message and shape in message
        assert "1 relationship(s) remain" in message
        assert "--allow-stale-overrides" not in message
        assert stored_state() == before
        assert not allowed()
    delete_relationships(
        RelationshipFilter(
            resource_type="spec/doc",
            relation=relation,
            subject_type=subject.type,
            subject_id=subject.id,
        )
    )
    oracle.write([fact], operation="DELETE")
    oracle.schema.WriteSchema(v1.WriteSchemaRequest(schema=changed), **oracle.rpc)
    sync(allow_stale_overrides=True)
    assert allowed()


@pytest.mark.contract("SCHEMA.subject-type-removal")
def test_subject_removal_owner_and_preexisting_mismatch(monkeypatch, tmp_path):
    text = arrow_policy()
    paths = sources(monkeypatch, tmp_path, spec_app=text)
    sync()
    restrict_parent()
    parent = SchemaRelation.objects.get(name="parent")
    before = stored_state()
    with pytest.raises(SchemaError, match="Cannot remove allowed type"):
        with schema_changes(allow_stale_overrides=True):
            SchemaRelation.objects.filter(pk=parent.pk).update(
                allowed_subjects=[{"type": "spec/project"}]
            )
    assert stored_state() == before
    # Historical, unowned policy data never declared folder; only new removals count.
    models.QuerySet(model=SchemaRelation, using="default").filter(pk=parent.pk).update(
        allowed_subjects=[{"type": "spec/project"}]
    )
    paths["spec_app"].write_text(text.replace("spec/folder | spec/project", "spec/project"))
    sync(force_overwrite=True, yes=True)
