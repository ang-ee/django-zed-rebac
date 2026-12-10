"""Schema admission and the public upgrade/repair commands."""

import re
from datetime import timedelta
from io import StringIO
from time import monotonic

import pytest
from authzed.api import v1
from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.core import checks
from django.core.management import call_command
from django.core.management.base import SystemCheckError
from django.db import connection
from django.db.migrations.state import ProjectState
from django.db.models import Case, Exists, OuterRef, Value, When
from django.utils import timezone

from rebac import (
    ObjectRef,
    PermissionResult,
    RelationshipTuple,
    SchemaError,
    SubjectRef,
    backend,
    share_id_sets,
    system_context,
    write_relationships,
)
from rebac.backends import reset_backend
from rebac.field_visibility import redacted_fields
from rebac.models import SchemaCaveat, SchemaOverride, SchemaPermission
from rebac.schema import parse_zed, validate_schema
from rebac.testing import install_schema
from spec.app.models import Doc
from spec.scenarios.data import Row
from spec.scenarios.library import materialize
from spec.scenarios.review import FUTURE, PAST, edge, subject, world
from spec.security import security_world
from spec.surfaces import library
from spec.surfaces.spicedb import SpiceDB

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.spicedb]


@pytest.mark.contract("ENF.field-m2m-check")
@pytest.mark.parametrize("location", ["active", "source"])
@pytest.mark.parametrize("reverse", [False, True])
def test_join_review_many_to_many_gate_is_a_check_error(
    settings, monkeypatch, tmp_path, location, reverse
):
    resource_type = "spec/folder" if reverse else "spec/fieldcollection"
    field = "field_collections" if reverse else "folders"
    invalid = f"""
definition auth/user {{}}
definition {resource_type} {{
    permission read = authenticated
    permission read__{field} = nil
}}
"""
    valid = """
definition auth/user {}
definition spec/fieldlink {
    permission read = authenticated
    permission read__folder = nil
}
"""
    config = apps.get_app_config("spec_app")
    source = tmp_path / "permissions.zed"
    with security_world(invalid if location == "active" else valid):
        if location == "source":
            source.write_text(invalid)
            monkeypatch.setattr(config, "rebac_schema", str(source), raising=False)
        for mode in ("allow", "redact"):
            settings.REBAC_FIELD_READ_MODE = mode
            errors = [
                message
                for message in checks.run_checks(tags=["rebac"], databases=["default"])
                if message.id == "rebac.E032"
            ]
            assert len(errors) == 1
            assert isinstance(errors[0], checks.Error)
            assert f"{resource_type}#read__{field}" in errors[0].msg
            assert "through" in errors[0].hint and "concrete" in errors[0].hint
        install_schema(valid)
        if location == "source":
            source.write_text(valid)
        assert not [
            message
            for message in checks.run_checks(tags=["rebac"], databases=["default"])
            if message.id == "rebac.E032"
        ]


@pytest.mark.contract("ENF.field-invalid-check")
@pytest.mark.parametrize("location", ["active", "source"])
@pytest.mark.parametrize(
    ("resource_type", "field", "invalid"),
    [
        ("writes/shelf", "attachments", True),
        ("spec/folder", "doc", True),
        ("spec/folder", "profile", True),
        ("spec/doc", "generic_parent", True),
        ("spec/doc", "no_such_field", False),
        ("spec/doc", "folder", False),
        ("spec/doc", "folder_id", False),
        ("spec/doc", "pk", False),
        ("tree/child", "name", False),
    ],
)
def test_field_gate_check_only_rejects_existing_virtual_fields(
    settings, monkeypatch, tmp_path, location, resource_type, field, invalid
):
    schema = f"""
definition auth/user {{}}
definition {resource_type} {{
    permission read = authenticated
    permission read__{field} = nil
}}
"""
    with security_world(schema if location == "active" else "definition auth/user {}"):
        if location == "source":
            source = tmp_path / "permissions.zed"
            source.write_text(schema)
            monkeypatch.setattr(
                apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False
            )
        for mode in ("allow", "redact"):
            settings.REBAC_FIELD_READ_MODE = mode
            errors = [
                message
                for message in checks.run_checks(tags=["rebac"], databases=["default"])
                if message.id == "rebac.E032"
            ]
            assert len(errors) == int(invalid)
            if invalid:
                assert isinstance(errors[0], checks.Error)
                assert f"{resource_type}#read__{field}" in errors[0].msg
                assert "concrete" in errors[0].hint


@pytest.mark.contract("ENF.field-invalid-check")
@pytest.mark.parametrize("location", ["active", "source"])
@pytest.mark.parametrize("mode", ["allow", "redact", "omit", "raise"])
def test_unresolved_read_prefix_remains_an_ordinary_permission(
    settings, monkeypatch, tmp_path, location, mode
):
    schema = """
definition auth/user {}
definition spec/doc {
    relation viewer: auth/user
    relation commenter: auth/user
    permission comment__direct = commenter
    permission read__direct = viewer + comment__direct
    permission read = read__direct
}
"""
    actor = SubjectRef.of("auth/user", "1")
    settings.REBAC_FIELD_READ_MODE = mode
    with security_world(schema):
        if location == "source":
            source = tmp_path / "permissions.zed"
            source.write_text(schema)
            monkeypatch.setattr(
                apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False
            )
        messages = checks.run_checks(tags=["rebac"], databases=["default"])
        assert not [message for message in messages if message.id == "rebac.E032"]
        assert not [message for message in messages if "read__direct" in message.msg]

        with system_context(reason="seed ordinary read-prefix permission test"):
            for pk in (1, 2, 3):
                Doc.objects.create(pk=pk, label=f"doc-{pk}")
        write_relationships(
            [
                RelationshipTuple(ObjectRef("spec/doc", "1"), "viewer", actor),
                RelationshipTuple(ObjectRef("spec/doc", "2"), "commenter", actor),
            ]
        )
        for action in ("read__direct", "read"):
            for pk, expected in (
                (1, PermissionResult.HAS_PERMISSION),
                (2, PermissionResult.HAS_PERMISSION),
                (3, PermissionResult.NO_PERMISSION),
            ):
                assert (
                    backend()
                    .check_access(
                        subject=actor, action=action, resource=ObjectRef("spec/doc", str(pk))
                    )
                    .result
                    == expected
                )
            rows = list(Doc.objects.with_actor(actor).with_action(action).order_by("pk"))
            assert [(row.pk, row.label) for row in rows] == [(1, "doc-1"), (2, "doc-2")]
            assert all(not redacted_fields(row) for row in rows)


@pytest.mark.contract("CONS.policy-fence", "SURF.embedded-same-rows")
@pytest.mark.parametrize("shape", ["owned", "plain-filter", "plain-count", "plain-update"])
def test_wide_embedded_scopes_keep_policy_fences(oracle_channel, record_property, shape):
    """R16/R16b: a seven-level diamond reaches a later fence past 1,000 cursors."""
    levels = 7
    lines = [
        "definition auth/user {}",
        "definition spec/role {",
        "relation member: auth/user",
        "}",
        "definition spec/doc {",
        "relation parent: spec/doc // rebac:field=parent",
        "relation viewer: auth/user",
        "relation admin: spec/role // rebac:const=admin",
    ]
    for level in range(levels):
        expression = f"(viewer + parent->p{level + 1:02d}) + parent->q{level + 1:02d}"
        lines += [
            f"permission p{level:02d} = {expression}",
            f"permission q{level:02d} = p{level:02d} + viewer",
        ]
    lines += [
        f"permission p{levels:02d} = viewer",
        f"permission q{levels:02d} = viewer",
        "permission read = p00",
        "permission staff = admin->member",
        "}",
    ]
    scenario = world(
        "\n".join(lines),
        [
            edge(f"spec/doc:{levels + 1}#viewer@auth/user:1"),
            edge("spec/role:admin#member@auth/user:1"),
        ],
        [
            Row("spec/doc", str(n), parent=str(n + 1) if n <= levels else None)
            for n in reversed(range(1, levels + 2))
        ],
        projected=[
            *(edge(f"spec/doc:{n}#parent@spec/doc:{n + 1}") for n in range(1, levels + 1)),
            *(edge(f"spec/doc:{n}#admin@spec/role:admin") for n in range(1, levels + 2)),
        ],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    assert oracle.decision(subject("auth/user:1"), "read", "spec/doc", "1") == (
        "HAS_PERMISSION",
        (),
    )
    expected = list(range(1, levels + 2))
    assert oracle.resources(subject("auth/user:1"), "staff", "spec/doc") == set(map(str, expected))
    actor = SubjectRef.of("auth/user", "1")
    with materialize(scenario), library.observation_scope():
        if shape == "owned":
            rows = (
                Doc.objects.with_actor(actor)
                .filter(label="doc-1")
                .filter(Exists(Doc.objects.with_actor(actor).filter(pk=OuterRef("pk"))))
                .scoped()
            )
            expected = [1]
        else:
            local = backend()
            wide = local.queryset_filter(model=Doc, subject=actor, action="read", using="default")
            staff = local.queryset_filter(model=Doc, subject=actor, action="staff", using="default")
            # Each predicate assembles separately. The small const-arrow scope
            # has no id sets, but used to retain a late fence CTE on SQLite 3.54.
            rows = Doc._base_manager.filter(wide).filter(staff)
        sql, _params = rows.query.sql_with_params()
        record_property("vendor", connection.vendor)
        record_property("database_version", str(connection.get_database_version()))
        record_property("from_items", len(re.findall(r"\b(?:FROM|JOIN)\b", sql)))
        record_property("fence_references", len(re.findall(r'FROM ["`]_*rebac_fence_', sql)))
        record_property(
            "fence_definitions", len(re.findall(r'["`]_*rebac_fence_[0-9a-f]+["`] AS', sql))
        )
        record_property(
            "id_set_definitions", len(re.findall(r'["`]_*rebac_ids_[0-9a-f]+["`] AS', sql))
        )
        if shape == "plain-count":
            result = rows.count()
            assert result == len(expected)
        elif shape == "plain-update":
            result = rows.update(label="updated")
            assert result == len(expected)
            assert list(Doc._base_manager.order_by("pk").values_list("pk", "label")) == [
                (pk, "updated") for pk in expected
            ]
        else:
            result = sorted(rows.values_list("pk", flat=True))
            assert result == expected
        record_property("result", str(result))


@pytest.mark.contract("CONS.policy-fence", "SURF.share-id-sets-same-rows")
@pytest.mark.parametrize("root", ["shared", "plain", "actor"])
def test_same_revision_backends_keep_distinct_fence_bindings(root):
    scenario = world(
        """
        definition auth/user {}
        definition spec/doc {
            relation reader: auth/user
            permission read = reader
        }
        """,
        [edge("spec/doc:1#reader@auth/user:1")],
        [Row("spec/doc", "1"), Row("spec/doc", "2")],
    )
    actor = SubjectRef.of("auth/user", "1")
    plain_fences = connection.vendor == "mysql" or (
        connection.vendor == "sqlite" and connection.get_database_version() >= (3, 54)
    )
    with materialize(scenario):
        first = backend()
        closed = first.queryset_filter(model=Doc, subject=actor, action="read", using="default")
        second = install_schema(scenario.zed)
        opened = second.queryset_filter(model=Doc, subject=actor, action="read", using="default")

        def base():
            if root == "shared":
                return share_id_sets(Doc._base_manager.all())
            if root == "actor":
                return Doc.objects.with_actor(actor).scoped()
            return Doc._base_manager.all()

        # Where fences share a definition, verify its name and binding before
        # invalidating one backend. SQLite 3.54 keeps its direct table reads.
        sql, _params = base().filter(opened & closed).query.sql_with_params()
        names = re.findall(r'["`](_*rebac_fence_[0-9a-f]+)["`] AS', sql)
        assert len(names) == (0 if plain_fences else 2 if root == "plain" else 1)
        assert len(set(names)) == (0 if plain_fences else 1)
        first.set_schema(parse_zed(scenario.zed + "\ndefinition spec/changed {}"))

        assert list(base().filter(closed).values_list("pk", flat=True)) == []
        assert list(base().filter(opened).values_list("pk", flat=True)) == [1]
        # The passing binding goes first as well as last. Incorrectly sharing
        # it would turn the stale annotation true and admit rows through AND.
        for left, right in ((opened, closed), (closed, opened)):
            assert list(base().filter(left | right).values_list("pk", flat=True)) == [1]
            assert not base().filter(left & right).exists()
        expected = [(1, False, True)] + ([] if root == "actor" else [(2, False, False)])
        for order in (
            (("opened", opened), ("closed", closed)),
            (("closed", closed), ("opened", opened)),
        ):
            rows = base().annotate(
                **{
                    name: Case(When(predicate, then=Value(True)), default=Value(False))
                    for name, predicate in order
                }
            )
            assert sorted(rows.values_list("pk", "closed", "opened")) == expected
            sql, _params = rows.query.sql_with_params()
            names = re.findall(r'["`](_*rebac_fence_[0-9a-f]+)["`] AS', sql)
            # If the closed annotation registers first, an actor root needs
            # passing definitions at both its annotation and WHERE boundaries.
            definitions = 2 + (root == "actor" and order[0][0] == "closed")
            assert len(names) == (0 if plain_fences else definitions)
            assert len(set(names)) == (0 if plain_fences else 1)
        assert list(base().exclude(closed).order_by("pk").values_list("pk", flat=True)) == (
            [1] if root == "actor" else [1, 2]
        )


@pytest.mark.contract("CONS.policy-fence")
@pytest.mark.parametrize("manual", [False, True])
def test_embedded_policy_fences_survive_revision_change(tmp_path, monkeypatch, manual):
    zed = """
        definition auth/user {}
        definition spec/doc {
            relation reader: auth/user
            permission read = reader
        }
    """
    scenario = world(zed, [edge("spec/doc:1#reader@auth/user:1")], [Row("spec/doc", "1")])
    source = tmp_path / "permissions.zed"
    source.write_text(zed)
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    actor = SubjectRef.of("auth/user", "1")
    with materialize(scenario):
        if not manual:
            call_command("rebac", "sync", stdout=StringIO(), stderr=StringIO())
            reset_backend()
        local = backend()
        old = local.queryset_filter(model=Doc, subject=actor, action="read", using="default")
        selected = Doc.objects.with_actor(actor).filter(old)
        assert list(selected.values_list("pk", flat=True)) == [1]
        # The new policy admits exactly the same rows, but a predicate pinned
        # before its publication must close, including beside a fresh one.
        if manual:
            local.set_schema(parse_zed(zed.replace("read = reader", "read = reader + reader")))
        else:
            target = SchemaPermission.objects.get(definition__resource_type="spec/doc", name="read")
            target.expression = "reader + reader"
            target.save(update_fields=["expression"])
        current = backend().queryset_filter(
            model=Doc, subject=actor, action="read", using="default"
        )
        assert list(selected.values_list("pk", flat=True)) == []
        mixed = Doc.objects.with_actor(actor).annotate(
            old=Case(When(old, then=Value(True)), default=Value(False)),
            new=Case(When(current, then=Value(True)), default=Value(False)),
        )
        assert list(mixed.values_list("pk", "old", "new")) == [(1, False, True)]
        assert not mixed.filter(old).exists()
        assert list(
            Doc.objects.with_actor(actor).filter(old | current).values_list("pk", flat=True)
        ) == [1]


@pytest.mark.contract("CONS.policy-fence", "DIV.expiring-override")
@pytest.mark.parametrize("recaveat", [False, True])
def test_embedded_policy_fences_keep_deadline_intervals(tmp_path, monkeypatch, recaveat):
    zed = """
        definition auth/user {}
        definition spec/doc {
            relation reader: auth/user
            relation blocked: auth/user
            permission read = reader
        }
    """
    if recaveat:
        zed = "caveat gate(on bool) { on }\n" + zed.replace(
            "reader: auth/user", "reader: auth/user with gate"
        )
    fact = (
        edge("spec/doc:1#reader@auth/user:1", caveat="gate", context=(("on", True),))
        if recaveat
        else edge("spec/doc:1#reader@auth/user:1")
    )
    scenario = world(zed, [fact], [Row("spec/doc", "1")])
    source = tmp_path / "permissions.zed"
    source.write_text(zed)
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    actor = SubjectRef.of("auth/user", "1")
    now = timezone.now()
    deadline = now + timedelta(minutes=1)
    with materialize(scenario):
        call_command("rebac", "sync", stdout=StringIO(), stderr=StringIO())
        reset_backend()
        target = (
            SchemaCaveat.objects.get(name="gate")
            if recaveat
            else SchemaPermission.objects.get(definition__resource_type="spec/doc", name="read")
        )
        SchemaOverride.objects.create(
            kind=SchemaOverride.KIND_RECAVEAT if recaveat else SchemaOverride.KIND_DISABLE,
            target_ct=ContentType.objects.get_for_model(target),
            target_pk=target.pk,
            expression="on || true" if recaveat else "blocked",
            reason="deadline fence specification",
            expires_at=deadline,
        )
        monkeypatch.setattr(timezone, "now", lambda: now)
        before = backend().queryset_filter(model=Doc, subject=actor, action="read", using="default")
        selected = Doc.objects.with_actor(actor).filter(before)
        assert list(selected.values_list("pk", flat=True)) == [1]
        monkeypatch.setattr(timezone, "now", lambda: deadline)
        assert list(selected.values_list("pk", flat=True)) == []
        after = backend().queryset_filter(model=Doc, subject=actor, action="read", using="default")
        assert not Doc.objects.with_actor(actor).filter(before & after).exists()
        assert list(
            Doc.objects.with_actor(actor).filter(before | after).values_list("pk", flat=True)
        ) == [1]
        if recaveat:
            # A recaveat retains its passed deadline: moving the clock back
            # must not reuse the CEL expression selected after it expired.
            monkeypatch.setattr(timezone, "now", lambda: now)
            assert not Doc.objects.with_actor(actor).filter(after).exists()


@pytest.mark.contract(
    "SCHEMA.checks-pending-migrations",
    "SCHEMA.sync-applies-declaration",
    "SCHEMA.undefined-reference",
)
@pytest.mark.django_db(transaction=True, databases="__all__")
@pytest.mark.usefixtures("supported_startup_models")
def test_stored_schema_check_and_repair(tmp_path, monkeypatch, oracle_channel):
    source = tmp_path / "permissions.zed"
    original = """// @rebac_package: spec.app
// @rebac_package_version: 1.0.0
// @rebac_schema_revision: 1
definition auth/user {}
definition spec/doc {
    relation reader: auth/user
    permission read = reader
}
"""
    source.write_text(original)
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    try:
        call_command("rebac", "sync", skip_checks=False, stdout=StringIO(), stderr=StringIO())
        # A historical Django model has the persisted columns, without today's
        # runtime write validation. This represents data written before upgrading;
        # no library implementation, patches or SQL participate in observations.
        historical = ProjectState.from_apps(apps).apps.get_model("rebac", "SchemaDefinition")
        historical.objects.filter(resource_type="auth/user").delete()
        reset_backend()
        with pytest.raises(SchemaError, match="undefined subject type"):
            backend().check_access(
                subject=SubjectRef.of("auth/user", "1"),
                action="read",
                resource=ObjectRef("spec/doc", "1"),
            )
        with pytest.raises(SystemCheckError) as refusal:
            call_command("check", tags=["rebac"], stdout=StringIO(), stderr=StringIO())
        assert str(refusal.value).count("rebac.E029") == 1
        assert "undefined subject type" in str(refusal.value)
        assert "rebac sync" in str(refusal.value)
        source.write_text(
            original.replace("revision: 1", "revision: 2").replace(
                "reader: auth/user", "reader: auth/user | auth/user:*"
            )
        )

        # Other checks still block repair, even though stored E029 is deferred.
        @checks.register("rebac")
        def unrelated_check(app_configs, **kwargs):
            return [checks.Error("unrelated configuration error", id="spec.E001")]

        try:
            with pytest.raises(SystemCheckError, match=r"spec\.E001"):
                call_command(
                    "rebac", "sync", skip_checks=False, stdout=StringIO(), stderr=StringIO()
                )
        finally:
            checks.registry.registry.registered_checks.remove(unrelated_check)
        call_command("rebac", "sync", skip_checks=False, stdout=StringIO(), stderr=StringIO())
        reset_backend()
        call_command("check", tags=["rebac"], stdout=StringIO(), stderr=StringIO())
        oracle = SpiceDB(oracle_channel)
        oracle.materialize(world(source.read_text(), [edge("spec/doc:1#reader@auth/user:1")]))
        write_relationships(
            [
                RelationshipTuple(
                    ObjectRef("spec/doc", "1"), "reader", SubjectRef.of("auth/user", "1")
                )
            ]
        )
        assert library.decision(subject("auth/user:1"), "read", "spec/doc", "1") == oracle.decision(
            subject("auth/user:1"), "read", "spec/doc", "1"
        )
    finally:
        reset_backend()
        call_command("flush", interactive=False, verbosity=0)


@pytest.mark.contract(
    "SCHEMA.spicedb-accepts-same", "SEM.expiration-absent", "SEM.expiration-future"
)
def test_expiration_before_union(oracle_channel):
    scenario = world(
        """
    use expiration
    definition auth/user {}
    definition spec/doc {
        relation viewer: auth/user with expiration | auth/user
        permission read = viewer
    }
    """,
        [
            edge("spec/doc:1#viewer@auth/user:1", expires_at=PAST),
            edge("spec/doc:2#viewer@auth/user:1", expires_at=FUTURE),
            edge("spec/doc:3#viewer@auth/user:1"),
        ],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope():
        for id_ in ("1", "2", "3"):
            assert library.decision(
                subject("auth/user:1"), "read", "spec/doc", id_
            ) == oracle.decision(subject("auth/user:1"), "read", "spec/doc", id_)


@pytest.mark.slow
@pytest.mark.contract("SCHEMA.spicedb-accepts-same", "SEM.wildcard-through-subject-set")
def test_schema_diamond_budget(oracle_channel):
    relations = []
    for level in range(22):
        for side in range(2):
            allowed = (
                "auth/user"
                if level == 21
                else f"spec/group#r{level + 1}a | spec/group#r{level + 1}b"
            )
            relations.append(f"relation r{level}{'ab'[side]}: {allowed}")
    text = (
        "definition auth/user {}\ndefinition spec/group {\n"
        + "\n".join(relations)
        + "\n}\ndefinition spec/doc {\nrelation reader: spec/group#r0a\n}"
    )
    oracle = SpiceDB(oracle_channel)
    oracle.schema.WriteSchema(v1.WriteSchemaRequest(schema=text), **oracle.rpc)
    schema = parse_zed(text)
    start = monotonic()
    assert validate_schema(schema) == []
    assert monotonic() - start < 3, "wildcard reach must memoize nodes, not visit every path"


@pytest.mark.contract("SCHEMA.spicedb-accepts-same")
def test_readme_quickstart(oracle_channel):
    from pathlib import Path

    text = Path("README.md").read_text().split("```zed\n", 1)[1].split("```", 1)[0]
    oracle = SpiceDB(oracle_channel)
    oracle.schema.WriteSchema(v1.WriteSchemaRequest(schema=text), **oracle.rpc)
    assert validate_schema(parse_zed(text)) == []
