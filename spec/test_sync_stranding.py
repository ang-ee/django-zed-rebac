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


# Release review P01-P11: public writes and test-authored oracle policies.
RELEASE_DOC = "definition auth/user {}\n" + DOC.replace(
    "    permission read", "    relation suspended: auth/user\n    permission read"
)
GENERIC_POLICY = """definition auth/user {}
definition spec/folder {
    relation blocked: auth/user
    permission is_blocked = blocked
}
definition spec/doc {
    relation viewer: auth/user
    relation blocked: auth/user
    relation parent: spec/doc | spec/folder // rebac:field={"path":"generic_parent","generic":true}
    permission is_blocked = blocked
    permission read = viewer - parent->is_blocked
}
"""


def oracle_schema(oracle, text):
    oracle.schema.WriteSchema(v1.WriteSchemaRequest(schema=text), **oracle.rpc)
    oracle.check_answers.clear()


def oracle_refuses(oracle, text, message):
    with pytest.raises(grpc.RpcError) as exc:
        oracle_schema(oracle, text)
    assert exc.value.code() in {
        grpc.StatusCode.INVALID_ARGUMENT,
        grpc.StatusCode.FAILED_PRECONDITION,
    }
    assert message in exc.value.details()


def write_facts(facts):
    write_relationships(
        RelationshipTuple(
            ObjectRef(f.type, f.id),
            f.relation,
            SubjectRef.of(f.subject.type, f.subject.id, f.subject.relation),
            caveat_name=f.caveat,
            caveat_context=dict(f.context),
            expires_at=f.expires_at,
        )
        for f in facts
    )


@pytest.mark.parametrize("writer", ["save", "update", "admin"])
def test_override_edit_replaces_own_restriction(
    monkeypatch, tmp_path, oracle_channel, writer, client, settings
):
    from django.contrib import admin
    from django.contrib.auth import get_user_model
    from django.urls import path

    sources(monkeypatch, tmp_path, spec_app=RELEASE_DOC)
    sync()
    target = SchemaPermission.objects.get(name="read")
    row = SchemaOverride.objects.create(
        kind="disable", target=target, expression="blocked", reason="deny"
    )
    created = row.created_at
    facts = [Fact("spec/doc", "1", r, Subject("auth/user", "1")) for r in ("viewer", "suspended")]
    write_facts(facts)
    oracle = SpiceDB(oracle_channel)
    oracle_schema(oracle, RELEASE_DOC.replace("read = viewer", "read = viewer - blocked"))
    oracle.write(facts)
    assert allowed() and oracle.check(Subject("auth/user", "1"), "read", "spec/doc", "1")
    if writer == "save":
        row.expression = "suspended"
        row.save()
    elif writer == "update":
        SchemaOverride.objects.filter(pk=row.pk).update(expression="suspended")
    else:
        # Exercise Django's real registered change form, with no private admin imports.
        monkeypatch.setattr(
            __import__(__name__, fromlist=["urlpatterns"]),
            "urlpatterns",
            [path("admin/", admin.site.urls)],
            raising=False,
        )
        settings.ROOT_URLCONF = __name__
        settings.AUTHENTICATION_BACKENDS = [
            "rebac.backends.RebacBackend",
            "django.contrib.auth.backends.ModelBackend",
        ]
        user = get_user_model().objects.create_superuser(username="operator", password="test")
        client.force_login(user, backend="django.contrib.auth.backends.ModelBackend")
        response = client.post(
            f"/admin/rebac/schemaoverride/{row.pk}/change/",
            {
                "kind": "disable",
                "target_ct": row.target_ct_id,
                "target_pk": row.target_pk,
                "expression": "suspended",
                "reason": "deny",
                "_save": "Save",
            },
        )
        assert response.status_code == 302, response.content.decode()
    oracle_schema(oracle, RELEASE_DOC.replace("read = viewer", "read = viewer - suspended"))
    row.refresh_from_db()
    assert row.expression == "suspended" and row.created_at == created
    assert not allowed() and not oracle.check(Subject("auth/user", "1"), "read", "spec/doc", "1")


@pytest.mark.parametrize("target_kind", ["permission", "caveat"])
def test_identical_replacement_cannot_orphan_restriction(monkeypatch, tmp_path, target_kind):
    text = RELEASE_DOC
    if target_kind == "caveat":
        text = CAVEAT + text.replace(
            "relation viewer: auth/user", "relation viewer: auth/user with gate"
        )
    sources(monkeypatch, tmp_path, spec_app=text)
    sync()
    if target_kind == "permission":
        target, _ = restricted_doc()
        values = {
            "definition": target.definition,
            "name": target.name,
            "expression": target.expression,
        }
    else:
        target = SchemaCaveat.objects.get(name="gate")
        SchemaOverride.objects.create(
            kind="recaveat", target=target, expression="false", reason="deny"
        )
        values = {"name": target.name, "params": target.params, "expression": target.expression}
        write_relationships(
            [
                RelationshipTuple(
                    ObjectRef("spec/doc", "1"),
                    "viewer",
                    U,
                    caveat_name="gate",
                    caveat_context={"flag": True},
                )
            ]
        )
    assert not allowed()
    before = stored_state()
    with pytest.raises(SchemaError, match="newly strand restrictive"):
        with schema_changes():
            type(target).objects.get(pk=target.pk).delete()
            type(target).objects.create(**values)
    assert stored_state() == before
    assert not allowed()
    sync(check=True)


@pytest.mark.contract("SCHEMA.subject-type-removal")
@pytest.mark.parametrize("expired", [False, True])
def test_expiration_removal_matches_spicedb(monkeypatch, tmp_path, oracle_channel, expired):
    from rebac.models import active_relationship_model

    text = "use expiration\n" + RELEASE_DOC.replace(
        "relation blocked: auth/user", "relation blocked: auth/user | auth/user with expiration"
    ).replace("read = viewer", "read = viewer - blocked")
    paths = sources(monkeypatch, tmp_path, spec_app=text)
    sync()
    instant = datetime(2000 if expired else 2099, 1, 1, tzinfo=UTC)
    facts = [
        Fact("spec/doc", "1", "viewer", Subject("auth/user", "1")),
        Fact("spec/doc", "1", "blocked", Subject("auth/user", "1"), expires_at=instant),
        Fact("spec/doc", "2", "blocked", Subject("auth/user", "1")),
    ]
    write_facts(facts)
    oracle = SpiceDB(oracle_channel)
    oracle_schema(oracle, text)
    oracle.write(facts)
    assert allowed() == expired
    assert oracle.check(Subject("auth/user", "1"), "read", "spec/doc", "1") == expired
    changed = text.replace("auth/user | auth/user with expiration", "auth/user")
    paths["spec_app"].write_text(changed)
    before = stored_state()
    with pytest.raises(SchemaError, match="1 expiring tuple"):
        with schema_changes(allow_stale_overrides=True):
            SchemaRelation.objects.filter(name="blocked").update(with_expiration=False)
    assert stored_state() == before
    if expired:
        # SpiceDB accepts this edit and reinterprets its expired row as live.
        # The local owner deliberately refuses that migration until deletion.
        oracle_schema(oracle, changed)
        assert not oracle.check(Subject("auth/user", "1"), "read", "spec/doc", "1")
    else:
        oracle_refuses(oracle, changed, "cannot remove allowed type")
    for options in (
        {"check": True},
        {},
        {"force_overwrite": True, "yes": True, "allow_stale_overrides": True},
    ):
        with pytest.raises(
            CommandError, match=r"auth/user with expiration.*spec/doc#blocked.*1 expiring tuple"
        ) as exc:
            sync(**options)
        assert f"({int(expired)} already expired)" in str(exc.value)
        assert "Delete those tuples first or use --prune-stale" in str(exc.value)
        assert stored_state() == before and allowed() == expired
    if expired:
        with pytest.raises(CommandError, match="Schema drift"):
            sync(check=True, prune_stale=True)
        assert stored_state() == before
        sync(prune_stale=True, yes=True)
    else:
        delete_relationships(
            RelationshipFilter(resource_type="spec/doc", resource_id="1", relation="blocked")
        )
        sync()
    oracle.write([facts[1]], operation="DELETE")
    oracle_schema(oracle, changed)
    assert allowed() and oracle.check(Subject("auth/user", "1"), "read", "spec/doc", "1")
    assert (
        active_relationship_model()
        .objects.filter(
            resource_type="spec/doc", resource_id="2", relation="blocked", expires_at__isnull=True
        )
        .count()
        == 1
    )


@pytest.mark.contract("SCHEMA.subject-type-removal")
@pytest.mark.parametrize("removed", ["specific", "generic"])
def test_remaining_subject_shape_covers_tuple(monkeypatch, tmp_path, oracle_channel, removed):
    union = "spec/team:core#member | spec/team#member"
    text = """definition auth/user {}
definition spec/team {
    relation member: auth/user
}
definition spec/doc {
    relation viewer: UNION
    permission read = viewer
}
""".replace("UNION", union)
    paths = sources(monkeypatch, tmp_path, spec_app=text)
    sync()
    facts = [
        Fact("spec/doc", "1", "viewer", Subject("spec/team", "core", "member")),
        Fact("spec/team", "core", "member", Subject("auth/user", "1")),
    ]
    write_facts(facts)
    # Fixed-id subjects are a rebac extension. Both local declarations cover
    # this tuple; SpiceDB receives its native subject-set counterpart.
    oracle = SpiceDB(oracle_channel)
    oracle_schema(oracle, text.replace(union, "spec/team#member"))
    oracle.write(facts)
    assert allowed() and oracle.check(Subject("auth/user", "1"), "read", "spec/doc", "1")
    remaining = "spec/team#member" if removed == "specific" else "spec/team:core#member"
    paths["spec_app"].write_text(text.replace(union, remaining))
    before = stored_state()
    with pytest.raises(CommandError, match="Schema drift"):
        sync(check=True)
    assert stored_state() == before
    sync()
    sync(prune_stale=True, yes=True)
    assert allowed() and oracle.check(Subject("auth/user", "1"), "read", "spec/doc", "1")


def generic_policy_rows(*, pointer="live", backed=True):
    from django.contrib.contenttypes.models import ContentType

    from rebac import system_context
    from spec.app.models import Doc, Folder

    with system_context(reason="generic sync fixture"):
        Folder.objects.create(pk=1)
        Doc.objects.create(
            pk=1,
            content_type=ContentType.objects.get_for_model(Folder),
            object_id=(None if pointer == "empty" else 999 if pointer == "dangling" else 1)
            if backed
            else None,
            label="ignored" if pointer == "filtered" else "live",
        )
    facts = [
        Fact("spec/doc", "1", "viewer", Subject("auth/user", "1")),
        Fact("spec/folder", "1", "blocked", Subject("auth/user", "1")),
    ]
    if not backed:
        facts.append(Fact("spec/doc", "1", "parent", Subject("spec/folder", "1")))
    write_facts(facts)
    return facts


@pytest.mark.contract("SCHEMA.subject-type-removal")
@pytest.mark.parametrize("multi", [False, True])
@pytest.mark.parametrize("pointer", ["live", "dangling", "empty", "filtered"])
def test_generic_type_removal_counts_filtered_pointers(
    monkeypatch, tmp_path, oracle_channel, multi, pointer
):
    import json

    from rebac import system_context
    from spec.app.models import Doc

    old = "spec/doc | spec/folder" if multi else "spec/folder"
    binding = json.dumps({"path": "generic_parent", "generic": multi, "filters": {"label": "live"}})
    text = GENERIC_POLICY.replace("spec/doc | spec/folder", old).replace(
        '{"path":"generic_parent","generic":true}', binding
    )
    paths = sources(monkeypatch, tmp_path, spec_app=text)
    sync()
    facts = generic_policy_rows(pointer=pointer)
    oracle = SpiceDB(oracle_channel)
    oracle_schema(oracle, text)
    projection = (
        []
        if pointer in {"empty", "filtered"}
        else [
            Fact(
                "spec/doc",
                "1",
                "parent",
                Subject("spec/folder", "999" if pointer == "dangling" else "1"),
            )
        ]
    )
    oracle.write([*facts, *projection])
    assert allowed() == (pointer != "live")
    assert oracle.check(Subject("auth/user", "1"), "read", "spec/doc", "1") == (pointer != "live")
    changed = text.replace(f"relation parent: {old}", "relation parent: spec/doc")
    paths["spec_app"].write_text(changed)
    if projection:
        oracle_refuses(oracle, changed, "cannot remove allowed type")
        before = stored_state()
        for options in (
            {"check": True},
            {},
            {"prune_stale": True, "yes": True},
            {"allow_stale_overrides": True},
        ):
            with pytest.raises(
                CommandError, match=r"spec/folder.*spec/doc#parent.*1 generic relationship"
            ):
                sync(**options)
            assert stored_state() == before
            assert allowed() == (pointer != "live")
        with system_context(reason="clear retired pointer"):
            Doc.objects.filter(pk=1).update(object_id=None)
        oracle.write(projection, operation="DELETE")
    oracle_schema(oracle, changed)
    sync()
    assert allowed() and oracle.check(Subject("auth/user", "1"), "read", "spec/doc", "1")


@pytest.mark.parametrize("change", ["arm", "folder_target", "doc_target"])
def test_generic_override_dependencies_still_refuse(monkeypatch, tmp_path, change):
    text = GENERIC_POLICY.replace("read = viewer - parent->is_blocked", "read = viewer")
    paths = sources(monkeypatch, tmp_path, spec_app=text)
    sync()
    generic_policy_rows()
    target = SchemaPermission.objects.get(definition__resource_type="spec/doc", name="read")
    SchemaOverride.objects.create(
        kind="disable", target=target, expression="parent->is_blocked", reason="deny"
    )
    assert not allowed()
    if change == "arm":
        changed = text.replace("spec/doc | spec/folder", "spec/doc")
    elif change == "folder_target":
        changed = text.replace("permission is_blocked = blocked", "permission renamed = blocked", 1)
    else:
        changed = text.replace(
            "    permission is_blocked = blocked\n    permission read", "    permission read"
        )
    paths["spec_app"].write_text(changed)
    before = stored_state()
    for options in ({"check": True}, {}, {"prune_stale": True, "yes": True}):
        with pytest.raises(
            CommandError, match=r"Cannot remove allowed type|newly strand restrictive"
        ):
            sync(**options)
        assert stored_state() == before and not allowed()


@pytest.mark.contract("SCHEMA.subject-type-removal")
def test_force_relation_deletion_requires_tuple_retirement(monkeypatch, tmp_path, oracle_channel):
    paths = sources(monkeypatch, tmp_path, spec_app=RELEASE_DOC)
    sync()
    fact = Fact("spec/doc", "1", "blocked", Subject("auth/user", "1"))
    write_facts([fact])
    oracle = SpiceDB(oracle_channel)
    oracle_schema(oracle, RELEASE_DOC)
    oracle.write([fact])
    changed = RELEASE_DOC.replace("    relation blocked: auth/user\n", "")
    oracle_refuses(oracle, changed, "cannot delete relation")
    paths["spec_app"].write_text(changed)
    before = stored_state()
    for options in (
        {"force_overwrite": True, "yes": True},
        {"force_overwrite": True, "check": True},
    ):
        with pytest.raises(
            CommandError, match=r"Cannot delete relation spec/doc#blocked.*1 relationship"
        ):
            sync(**options)
        assert stored_state() == before
    with pytest.raises(CommandError, match="Schema drift"):
        sync(prune_stale=True, check=True)
    assert stored_state() == before
    oracle.write([fact], operation="DELETE")
    oracle_schema(oracle, changed)
    sync(prune_stale=True, yes=True)
    assert not SchemaRelation.objects.filter(name="blocked").exists()


def test_unchanged_provisioning_with_partial_expired_and_stale_overrides(monkeypatch, tmp_path):
    text = GENERIC_POLICY.replace(
        "read = viewer - parent->is_blocked", "read = viewer\n    permission gone_ref = viewer"
    )
    text = text.replace(
        "    permission is_blocked = blocked\n    permission read", "    permission read"
    )
    paths = sources(monkeypatch, tmp_path, spec_app=text)
    sync(prune_stale=True, yes=True)
    generic_policy_rows()
    target = SchemaPermission.objects.get(definition__resource_type="spec/doc", name="read")
    for expression, expires in (
        ("parent->is_blocked", None),
        ("viewer", datetime(2000, 1, 1, tzinfo=UTC)),
        ("gone_ref", None),
    ):
        SchemaOverride.objects.create(
            kind="disable",
            target=target,
            expression=expression,
            expires_at=expires,
            reason="provision",
        )
    paths["spec_app"].write_text(text.replace("\n    permission gone_ref = viewer", ""))
    sync(prune_stale=True, yes=True, allow_stale_overrides=True)
    assert not allowed()
    for _ in range(2):
        sync(prune_stale=True, yes=True)
        sync(prune_stale=True, force_overwrite=True, yes=True)
    sync(check=True)
    sync(check=True, prune_stale=True)
    assert not allowed()


@pytest.mark.contract("SCHEMA.subject-type-removal")
def test_stored_to_backed_conversion_requires_tuple_retirement(monkeypatch, tmp_path):
    text = GENERIC_POLICY.replace(' // rebac:field={"path":"generic_parent","generic":true}', "")
    paths = sources(monkeypatch, tmp_path, spec_app=text)
    sync()
    generic_policy_rows(backed=False)
    assert not allowed()
    paths["spec_app"].write_text(GENERIC_POLICY)
    before = stored_state()
    for options in ({"check": True}, {}, {"allow_stale_overrides": True}):
        with pytest.raises(
            CommandError, match=r"Cannot add a backing.*1 relationship.*--prune-stale"
        ):
            sync(**options)
        assert stored_state() == before and not allowed()
    with pytest.raises(CommandError, match="Schema drift"):
        sync(check=True, prune_stale=True)
    assert stored_state() == before and not allowed()
    sync(prune_stale=True, yes=True)
    assert allowed()
    from rebac.models import active_relationship_model

    assert (
        not active_relationship_model()
        .objects.filter(resource_type="spec/doc", relation="parent")
        .exists()
    )


@pytest.mark.parametrize("kind", ["extend", "disable"])
@pytest.mark.parametrize("expression", ["((", "no_such_name", "viewer +"])
def test_expired_override_validates_at_reactivation(monkeypatch, tmp_path, kind, expression):
    from rebac.schema import ParseError

    sources(monkeypatch, tmp_path, spec_app=RELEASE_DOC)
    sync()
    target = SchemaPermission.objects.get(name="read")
    if expression != "no_such_name":
        before = stored_state()
        with pytest.raises(ParseError):
            SchemaOverride.objects.create(
                kind=kind,
                target=target,
                expression=expression,
                reason="expired syntax",
                expires_at=datetime(2000, 1, 1, tzinfo=UTC),
            )
        assert stored_state() == before
        return
    row = SchemaOverride.objects.create(
        kind=kind,
        target=target,
        expression=expression,
        reason="expired",
        expires_at=datetime(2000, 1, 1, tzinfo=UTC),
    )
    write_relationships([RelationshipTuple(ObjectRef("spec/doc", "1"), "viewer", U)])
    assert allowed()
    sync(prune_stale=True, yes=True)
    before = stored_state()
    with pytest.raises(SchemaError):
        SchemaOverride.objects.filter(pk=row.pk).update(expires_at=None)
    assert stored_state() == before and allowed()


@pytest.mark.contract("SCHEMA.subject-type-removal")
@pytest.mark.parametrize("routing", ["other_alias", "no_table"])
def test_subject_guard_never_skips_relationship_router(monkeypatch, tmp_path, settings, routing):
    sources(monkeypatch, tmp_path, spec_app=RELEASE_DOC)
    sync()
    write_relationships([RelationshipTuple(ObjectRef("spec/doc", "1"), "blocked", U)])
    target = SchemaRelation.objects.get(name="blocked")
    before = stored_state()

    class RelationshipRouter:
        def db_for_write(self, model, **hints):
            if (
                model.__name__ in {"Relationship", "RelationshipRegistry"}
                and routing == "other_alias"
            ):
                return "elsewhere"
            return None

        def allow_migrate(self, db, app_label, model_name=None, **hints):
            if model_name in {"relationship", "relationshipregistry"} and routing == "no_table":
                return False
            return None

    settings.DATABASE_ROUTERS = [RelationshipRouter()]
    with pytest.raises(SchemaError, match=r"relationships live on|does not migrate"):
        target.delete()
    assert stored_state() == before


def test_sync_wraps_final_validation_errors(monkeypatch, tmp_path):
    text = CAVEAT + RELEASE_DOC.replace(
        "relation viewer: auth/user", "relation viewer: auth/user with gate"
    )
    paths = sources(monkeypatch, tmp_path, spec_app=text)
    sync()
    SchemaOverride.objects.create(
        kind="recaveat",
        target=SchemaCaveat.objects.get(name="gate"),
        expression="flag && false",
        reason="deny",
    )
    paths["spec_app"].write_text(
        text.replace("gate(flag bool) { flag }", "gate(enabled bool) { enabled }")
    )
    before = stored_state()
    for options in ({"check": True}, {}):
        with pytest.raises(CommandError, match="flag"):
            sync(**options)
        assert stored_state() == before


def test_sync_check_signals_fire_inside_rolled_back_trial(monkeypatch, tmp_path):
    from django.db.models.signals import post_delete

    text = RELEASE_DOC.replace(
        "    permission read", "    permission temporary = viewer\n    permission read"
    )
    paths = sources(monkeypatch, tmp_path, spec_app=text)
    sync()
    paths["spec_app"].write_text(RELEASE_DOC)
    observed, committed = [], []

    def deleted(sender, instance, using, **kwargs):
        observed.append(instance.name)
        transaction.on_commit(lambda: committed.append(instance.name), using=using)

    before = stored_state()
    post_delete.connect(deleted, sender=SchemaPermission)
    try:
        with pytest.raises(CommandError, match="Schema drift"):
            sync(check=True)
        assert observed == ["temporary"] and committed == []
        assert stored_state() == before
        sync()
        assert observed == ["temporary", "temporary"] and committed == ["temporary"]
    finally:
        post_delete.disconnect(deleted, sender=SchemaPermission)
