"""Sync decides override strandings on its actual, rollback-safe write."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from io import StringIO
from threading import Event

import pytest
from django.apps import apps
from django.core import checks
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, connections

from rebac import ObjectRef, RelationshipTuple, SubjectRef, backend, write_relationships
from rebac.backends import reset_backend
from rebac.models import PackageManagedRecord, SchemaCaveat, SchemaOverride, SchemaPermission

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
        assert f"rebac.W010: Override {override.pk} (disable)" in out.getvalue()
        assert "Sync complete." not in out.getvalue()
        assert stored_state() == before
        assert not allowed()
    assert len(set(reasons)) == 1
    sync(allow_stale_overrides=True)
    assert allowed()
    assert any(
        str(override.pk) in issue.msg
        for issue in checks.run_checks(tags=["rebac"])
        if issue.id == "rebac.W010"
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
        if not expired:
            with pytest.raises(CommandError, match="newly strand restrictive"):
                call_command(
                    "rebac",
                    "sync",
                    check=check,
                    force_overwrite=True,
                    yes=True,
                    stdout=out,
                    stderr=out,
                )
            assert str(override.pk) in out.getvalue()
            assert stored_state() == before
        elif check:
            with pytest.raises(CommandError, match="Schema drift"):
                call_command(
                    "rebac", "sync", check=True, force_overwrite=True, stdout=out, stderr=out
                )
            assert stored_state() == before
        else:
            call_command("rebac", "sync", force_overwrite=True, yes=True, stdout=out, stderr=out)
        if expired:
            assert "rebac.W010: Override" not in out.getvalue()
    if not expired:
        sync(force_overwrite=True, yes=True, allow_stale_overrides=True)
        assert any(
            str(override.pk) in issue.msg
            for issue in checks.run_checks(tags=["rebac"])
            if issue.id == "rebac.W010"
        )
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
