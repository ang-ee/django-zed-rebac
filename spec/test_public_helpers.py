"""Public helpers for a schema operation, its declarations and a queryset write."""

import ast
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext
from importlib import import_module
from pathlib import Path

import pytest
from django.db import connection, connections
from django.db.models import Value

import rebac
import rebac.schema
from rebac import (
    KEY_CHUNK,
    ObjectRef,
    RelationshipTuple,
    SubjectRef,
    backend,
    by_key,
    row_alias,
    schema_operation,
    statement_keys,
    system_context,
)
from rebac.backends import reset_backend
from rebac.models import SchemaOverride, SchemaPermission
from rebac.schema import (
    Definition,
    Permission,
    Relation,
    Schema,
    field_gated_actions,
    find_permission,
    find_relation,
    parse_zed,
    permission_object_sources,
    permission_sources,
    permissions_reaching_relation,
    relation_dependencies,
    subject_allowed_by_relation,
)
from spec.app.models import Doc, Key
from spec.databases import close_worker_connections, route_to
from spec.security import security_world
from spec.test_query_consumption import publish_compile_policy
from spec.test_sync_stranding import sources, sync

# documented but missing from the block; a spec bug; this set may only shrink
KNOWN_BLOCK_GAPS = {
    "AllowedSubject",
    "AttributeBinding",
    "Caveat",
    "CaveatParam",
    "ConstBinding",
    "FieldBinding",
    "PermArrow",
    "PermBinOp",
    "PermExpr",
    "PermNil",
    "PermRef",
    "PermissionSources",
    "accessible_is_exact",
    "live_backed_resource_types",
    "named_object_refs",
    "parse_permission_expression",
    "relation_is_writable",
    "render_allowed_subject",
    "render_zed",
    "resolve_schema_path",
}


@pytest.mark.contract("SURF.public-api-block")
def test_public_api_block_matches_exports():
    path = Path(__file__).resolve().parents[1] / "docs" / "ARCHITECTURE.md"
    section = path.read_text().split("## Public API surface\n", 1)[1]
    block = section.split("```python\n", 1)[1].split("```", 1)[0]
    documented = {}
    for statement in ast.parse(block).body:
        if isinstance(statement, ast.ImportFrom):
            module = import_module(statement.module)
            for name in statement.names:
                assert hasattr(module, name.name), f"{statement.module}.{name.name}"
                documented.setdefault(statement.module, set()).add(name.name)
    assert set(rebac.__all__) == documented["rebac"]
    schema_exports = set(rebac.schema.__all__)
    assert documented["rebac.schema"] <= schema_exports
    assert schema_exports - documented["rebac.schema"] == KNOWN_BLOCK_GAPS


@pytest.fixture
def policy(transactional_db, tmp_path, monkeypatch):
    sources(
        monkeypatch,
        tmp_path,
        spec_app="""
        use typechecking
        definition auth/user {}
        definition spec/folder {
            relation owner: auth/user
            permission read = owner
        }
        definition spec/doc {
            relation viewer: auth/user
            relation editor: auth/user
            relation folder: spec/folder
            permission edit = (editor & authenticated)
            permission read = (viewer + folder->read)
            permission read__a = viewer
            permission read__b = viewer
            permission write__a = editor
        }
        """,
    )
    sync()
    SchemaOverride.objects.create(
        kind="extend",
        target=SchemaPermission.objects.get(definition__resource_type="spec/doc", name="read"),
        expression="edit",
        reason="Editors can read documents",
    )
    yield backend()
    reset_backend()


@pytest.mark.contract("SURF.public-helpers", "SCHEMA.backend-schema")
@pytest.mark.parametrize("fail", [False, True], ids=["return", "exception"])
def test_schema_operation_pins_until_outer_exit(policy, fail):
    def publish():
        try:
            # Historical models publish on another connection without a local
            # invalidation, just as a policy writer in another process would.
            publish_compile_policy("add_gate", notified=False)
        finally:
            close_worker_connections(connections.all(initialized_only=True))

    @schema_operation
    def nested():
        return find_permission(policy.schema().get_definition("spec/doc"), "read__label")

    @schema_operation
    def outer():
        assert nested() is None
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(publish).result()
        assert SchemaPermission.objects.filter(name="read__label").exists()
        assert nested() is None
        if fail:
            raise RuntimeError("operation failed")

    with pytest.raises(RuntimeError, match="operation failed") if fail else nullcontext():
        outer()
    assert nested().name == "read__label"


@pytest.mark.contract("SURF.public-helpers")
def test_schema_declarations():
    schema = parse_zed("""
        use typechecking
        definition auth/user {}
        definition spec/group {
            relation member: auth/user // rebac:attribute={"field":"kind","resource":"staff","value":"staff"}
            permission read = member
        }
    """)
    assert isinstance(schema, Schema)
    group = schema.get_definition("spec/group")
    assert isinstance(group, Definition)
    assert group in schema.definitions and group.resource_type == "spec/group"
    assert schema.get_definition("spec/unknown") is None
    (member,) = group.relations
    assert isinstance(member, Relation)
    assert member.name == "member" and len(member.allowed_subjects) == 1
    assert member.backing is not None and member.has_backing()
    assert member.has_backing("staff") and not member.has_backing("other")
    (read,) = group.permissions
    assert isinstance(read, Permission) and read.name == "read"


@pytest.mark.contract("SURF.public-helpers")
def test_find_relation(policy):
    doc = policy.schema().get_definition("spec/doc")
    assert find_relation(doc, "viewer").name == "viewer"
    assert find_relation(doc, "read") is None
    assert find_relation(doc, "missing") is None


@pytest.mark.contract("SURF.public-helpers")
def test_find_permission(policy):
    doc = policy.schema().get_definition("spec/doc")
    assert find_permission(doc, "read").name == "read"
    assert find_permission(doc, "viewer") is None
    assert find_permission(doc, "missing") is None


@pytest.mark.contract("SURF.public-helpers")
def test_field_gated_actions(policy):
    doc = policy.schema().get_definition("spec/doc")
    assert field_gated_actions(doc, "read") == {"read__a", "read__b"}
    assert field_gated_actions(doc, "write") == {"write__a"}
    assert field_gated_actions(doc, "delete") == frozenset()


@pytest.mark.contract("SURF.public-helpers")
def test_subject_allowed_by_relation():
    schema = parse_zed("""
        use typechecking
        caveat active(enabled bool) { enabled }
        definition auth/user {}
        definition auth/group { relation member: auth/user }
        definition spec/key {}
        definition spec/doc {
            relation viewer: auth/user with active | auth/group#member | spec/key:*
        }
    """)
    viewer = find_relation(schema.get_definition("spec/doc"), "viewer")
    user = SubjectRef.of("auth/user", "1")
    members = SubjectRef.of("auth/group", "team", "member")
    assert subject_allowed_by_relation(viewer, user)
    assert subject_allowed_by_relation(viewer, user, caveat_name="active")
    assert not subject_allowed_by_relation(viewer, user, caveat_name="other")
    assert not subject_allowed_by_relation(viewer, user, caveat_name="")
    assert subject_allowed_by_relation(viewer, members, caveat_name="")
    assert not subject_allowed_by_relation(viewer, members, caveat_name="active")
    assert not subject_allowed_by_relation(viewer, SubjectRef.of("auth/group", "team"))
    assert subject_allowed_by_relation(viewer, SubjectRef.of("spec/key", "*"))
    assert not subject_allowed_by_relation(viewer, SubjectRef.of("spec/key", "1"))
    assert not subject_allowed_by_relation(viewer, SubjectRef.of("auth/user", "*"))


@pytest.mark.contract("SCHEMA.permission-sources")
def test_permission_sources(policy):
    found = permission_sources(policy.schema(), "spec/doc", "read")
    assert found.direct_relations == {"viewer", "editor"}
    assert found.arrows == {("folder", "read")}
    assert found.builtins == {"authenticated"}
    assert found.subpermissions == {"edit"}


@pytest.mark.contract("SCHEMA.introspection-other")
def test_relation_dependencies(policy):
    assert relation_dependencies(policy.schema(), "spec/doc", "read") == {
        "viewer",
        "editor",
        "folder",
    }


@pytest.mark.contract("SCHEMA.introspection-other")
def test_permissions_reaching_relation(policy):
    assert permissions_reaching_relation(policy.schema(), "spec/doc", "editor") == {
        "edit",
        "read",
        "write__a",
    }


@pytest.mark.contract("SCHEMA.permission-object-sources")
def test_permission_object_sources():
    schema = parse_zed("""
        use typechecking
        definition auth/user {}
        definition spec/role { relation member: auth/user }
        definition spec/doc {
            relation viewer: spec/role:reader#member
            relation blocked: spec/role:banned#member
            permission read = (viewer - blocked)
        }
    """)
    assert permission_object_sources(schema, "spec/doc", "read", object_type="spec/role") == {
        ObjectRef("spec/role", "reader")
    }


@pytest.mark.contract("SURF.public-helpers")
def test_statement_keys(policy):
    actor = SubjectRef.of("auth/user", "1")
    with system_context(reason="Seed documents for key selection"):
        Doc.objects.bulk_create(Doc(pk=pk) for pk in (3, 1, 2, 4))
    policy.write_relationships(
        RelationshipTuple(ObjectRef("spec/doc", pk), "viewer", actor) for pk in ("1", "3", "4")
    )
    rows = Doc.objects.with_actor(actor).exclude(pk=4).order_by("-pk")
    assert statement_keys(rows) == [1, 3]
    assert statement_keys(rows.filter(pk=2)) == []


@pytest.mark.contract("SURF.public-helpers", "COST.write-gate-batching")
@pytest.mark.django_db
def test_key_chunk():
    parts = by_key(Key.objects.all(), range(KEY_CHUNK + 1))
    assert [len(keys) for keys, _ in parts] == [5_000, 1]


@pytest.mark.contract("SURF.public-helpers", "COST.write-gate-batching")
@pytest.mark.django_db(transaction=True, databases="__all__")
@pytest.mark.parametrize(
    "using", ["default", pytest.param("second", marks=pytest.mark.second_database)]
)
def test_by_key_reserves_lazy_scope_on_queryset_database(using, record_property):
    schema = """
        use typechecking
        definition auth/user {}
        definition spec/doc {
            relation viewer: auth/user
            permission read = viewer
        }
    """
    actor = SubjectRef.of("auth/user", "1")
    keys = range(1, 301)
    with security_world(schema, using=using):
        with system_context(reason="Seed documents for scoped batches"):
            Doc.objects.using(using).bulk_create(Doc(pk=pk) for pk in (1, 2, 150, 299, 300))
        backend().write_relationships(
            RelationshipTuple(ObjectRef("spec/doc", pk), "viewer", actor)
            for pk in ("1", "150", "299", "300")
        )
        # Keep the scope lazy. The projection and filter bind parameters too.
        rows = (
            Doc.objects.using(using)
            .with_actor(actor)
            .annotate(tag=Value("selected"))
            .filter(pk__lt=300)
            .order_by("pk")
            .values_list("pk", "tag")
        )
        db = connections[using]
        seen = []
        binds = []

        def count_binds(execute, sql, params, many, context):
            binds.append(len(params or ()))
            return execute(sql, params, many, context)

        with ExitStack() as stack:
            if db.vendor == "sqlite":
                # Measure the scoped SELECT before adding any keys. Its fixed
                # cost varies with the layout and the enabled read mechanisms.
                with db.execute_wrapper(count_binds):
                    assert list(rows.all()) == [(pk, "selected") for pk in (1, 150, 299)]
                fixed = max(binds)
                record_property("spec.scoped_query_parameters", fixed)
                limit = sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER
                previous = db.connection.setlimit(limit, fixed + 100)
                stack.callback(db.connection.setlimit, limit, previous)
            for part, selected in by_key(rows, keys):
                assert selected.db == using
                if db.vendor == "sqlite":
                    assert len(part) <= 100, (fixed, len(part))
                assert list(selected) == [(pk, "selected") for pk in (1, 150, 299) if pk in part]
                seen.extend(part)
        assert seen == list(keys)


@pytest.mark.contract("SURF.public-helpers", "COST.write-gate-batching")
@pytest.mark.django_db(transaction=True)
def test_by_key_respects_queryset_and_update_parameter_limit():
    keys = range(1, KEY_CHUNK + 2)
    with system_context(reason="Seed documents for a batched write"):
        Doc._base_manager.bulk_create(Doc(pk=pk) for pk in range(1, keys.stop + 1))
    rows = Doc._base_manager.filter(pk__gt=1).order_by("pk")
    values = {"label": "updated"}
    seen = []
    with ExitStack() as stack:
        if connection.vendor == "sqlite":
            # Exercise a real bind limit below KEY_CHUNK, including the
            # parameters for the existing filter and the assignment.
            limit = sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER
            previous = connection.connection.setlimit(limit, 999)
            stack.callback(connection.connection.setlimit, limit, previous)
        for part, selected in by_key(rows, keys, values=values):
            assert 0 < len(part) <= KEY_CHUNK
            expected = [pk for pk in part if pk > 1]
            assert list(selected.values_list("pk", flat=True)) == expected
            assert selected.update(**values) == len(expected)
            seen.extend(part)
    assert seen == list(keys)
    assert list(rows.filter(**values).values_list("pk", flat=True)) == list(keys[1:])
    ((part, empty),) = by_key(rows, [])
    assert part == () and not empty.exists()


@pytest.mark.second_database
@pytest.mark.django_db(transaction=True, databases=["default", "second"])
@pytest.mark.contract(
    "SURF.public-helpers", "ROUTE.instance-read-question", "ROUTE.instance-write-question"
)
def test_row_alias(monkeypatch):
    with route_to("second"), system_context(reason="Read from the replica"):
        Doc.objects.create(pk=1)
        doc = Doc.objects.get(pk=1)
    assert row_alias(doc, "write") == "second"
    with route_to("default"):
        assert row_alias(doc, "read") == "second"
        assert row_alias(doc, "read__label") == "second"
        assert row_alias(doc, "write") == "default"
        assert row_alias(doc) == "default"
        monkeypatch.setattr(Doc._meta, "rebac_default_action", "view", raising=False)
        assert row_alias(doc, "view") == "second"
        assert row_alias(doc, "read") == "second"
        assert row_alias(Doc(pk=1), "read") is None
        assert row_alias(Doc(pk=1), "write") is None


@pytest.mark.contract("SURF.public-helpers")
def test_row_alias_without_a_model():
    assert row_alias(object()) is None
    assert row_alias(object(), "read") is None
