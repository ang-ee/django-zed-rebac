"""Owned lineage writes validate data and gate the exact stored destination."""

import copy
import threading
from contextlib import nullcontext

import pytest
from django.db import DataError, IntegrityError, connection, models, transaction
from django.db.models import Case, F, Value, When
from django.db.models.functions import Concat, Substr
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from rebac import PermissionDenied, RelationshipTuple, actor_context, sudo, system_context
from rebac.errors import LineageValidationError
from rebac.testing import install_schema
from spec.app.models import TreeChild, TreeNode, TreeNullable, TreeProxy, TreeScope
from spec.test_lineage_backing import BINDING, SCHEMA, allowed, node, people, ref, subject
from spec.test_lineage_backing import policy as policy

pytestmark = pytest.mark.django_db(transaction=True)


def move(rows, moved, destination, *, space=None, **expressions):
    new = destination.path + f"{moved.pk:06d}/"
    values = {
        "path": Concat(Value(new), Substr("path", len(moved.path) + 1)),
        "parent": Case(
            When(pk=moved.pk, then=Value(destination.pk)),
            default=F("parent"),
            output_field=TreeNode._meta.get_field("parent").target_field,
        ),
    }
    if space is not None:
        values["space"] = space
    return rows.filter(path__startswith=moved.path, space=moved.space).update(
        **(values | expressions)
    )


@pytest.mark.contract("WRT.lineage-gate", "WRT.lineage-update", "WRT.lineage-bulk-update")
@pytest.mark.parametrize("surface", ["update", "base", "bulk_update"])
def test_actor_move_uses_database_computed_values(policy, surface):
    with sudo(reason="move world"):
        alice, bob = people()
        root = node(1, owner=alice, space=1)
        child = node(2, root, owner=bob)
        dest = node(3, owner=alice, space=2)
    actor = subject(alice)
    original = list(
        TreeNode._base_manager.order_by("pk").values("pk", "path", "parent_id", "space")
    )

    def write():
        if surface == "base":
            with actor_context(actor):
                return move(TreeNode._base_manager, root, dest, space=2)
        if surface == "update":
            return move(TreeNode.objects.with_actor(actor), root, dest, space=2)
        rows = list(TreeNode._base_manager.filter(pk__in=[root.pk, child.pk]).order_by("pk"))
        for row in rows:
            row.path = dest.path + row.path[1:]
            row.space = 2
            if row.pk == root.pk:
                row.parent_id = dest.pk
        return TreeNode.objects.with_actor(actor).bulk_update(rows, ["path", "space", "parent"])

    with pytest.raises(PermissionDenied):
        write()
    assert (
        list(TreeNode._base_manager.order_by("pk").values("pk", "path", "parent_id", "space"))
        == original
    )
    policy.write_relationships([RelationshipTuple(ref(child), "viewer", actor)])
    assert write() == 2
    assert TreeNode._base_manager.get(pk=root.pk).parent_id == dest.pk
    assert TreeNode._base_manager.get(pk=child.pk).path == dest.path + child.path[1:]
    assert "2" in allowed(policy, subject(bob))


@pytest.mark.contract("WRT.lineage-update-fields", "WRT.lineage-gate")
@pytest.mark.parametrize("variant", ["unwritten_scope", "unwritten_path", "deferred"])
def test_partial_save_cannot_hide_the_stored_destination(policy, variant):
    # Explicit segments permit two roots in different scopes.
    install_schema(SCHEMA.replace(BINDING, BINDING[:-1] + ',"segment":"serial"}'))
    with sudo(reason="partial save world"):
        alice, bob = people()
        victim = TreeNode.objects.create(pk=1, serial=1, path="/000001/", owner=bob, space=1)
        child = TreeNode.objects.create(
            pk=2, serial=2, path="/000001/000002/", parent=victim, owner=bob, space=1
        )
        mine = TreeNode.objects.create(
            pk=3,
            serial=1 if variant == "unwritten_path" else 3,
            path="/000001/" if variant == "unwritten_path" else "/000003/",
            owner=alice,
            space=2 if variant == "unwritten_path" else 1,
        )
    original = TreeNode._base_manager.get(pk=mine.pk)
    rows = TreeNode._base_manager
    row = (
        rows.only("path", "owner", "serial").get(pk=mine.pk)
        if variant == "deferred"
        else rows.get(pk=mine.pk)
    )
    if variant == "unwritten_path":
        row.path, row.space = "/999999/", 1
        fields = ["space"]
    else:
        row.path = victim.path
        if variant == "unwritten_scope":
            row.space = 2
        fields = ["path"]
    with pytest.raises(PermissionDenied):
        row.with_actor(subject(alice)).save(update_fields=fields)
    saved = TreeNode._base_manager.get(pk=mine.pk)
    assert (saved.path, saved.space) == (original.path, original.space)
    assert not policy.has_access(subject=subject(alice), action="lineal", resource=ref(child))


@pytest.mark.contract("WRT.lineage-update-fields", "WRT.lineage-instance")
def test_partial_validation_uses_only_written_columns_and_leaves_deferred_fields(policy):
    with sudo(reason="partial values"):
        row = node(1, space=1)
        loaded = TreeNode._base_manager.only("name").get(pk=row.pk)
        loaded.name = "renamed"
        loaded.save()
        assert "path" in loaded.get_deferred_fields()
        row.path, row.space = "/garbage/", 2
        row.save(update_fields=["space"])
    assert TreeNode._base_manager.get(pk=1).path == "/000001/"


@pytest.mark.contract(
    "WRT.lineage-instance",
    "WRT.lineage-bulk-create",
    "WRT.lineage-update",
    "WRT.lineage-bulk-update",
    "WRT.lineage-squatting",
    "ENF.disabled-lineage",
)
@pytest.mark.parametrize("mode", ["actor", "sudo", "system", "disabled"])
@pytest.mark.parametrize(
    "surface",
    ["save", "update_fields", "bulk_create", "base_create", "update", "base_update", "bulk_update"],
)
@pytest.mark.parametrize("bad", ["/000004/", "/2", None])
def test_invalid_paths_are_constraints_on_every_write(policy, mode, surface, bad):
    with sudo(reason="validation world"):
        alice, _ = people()
        original = node(1, owner=alice)
    actor = subject(alice)
    scope = {
        "actor": actor_context(actor),
        "sudo": sudo(reason="validation"),
        "system": system_context(reason="validation"),
        "disabled": override_settings(REBAC_ENABLED=False),
    }[mode]
    refused = (LineageValidationError, IntegrityError) if bad is None else LineageValidationError
    with scope, pytest.raises(refused):
        if surface in {"bulk_create", "base_create"}:
            manager = TreeNode._base_manager if surface == "base_create" else TreeNode.objects
            manager.bulk_create([TreeNode(pk=3, path=bad, owner=alice)])
        elif surface in {"update", "base_update"}:
            manager = TreeNode._base_manager if surface == "base_update" else TreeNode.objects
            manager.filter(pk=1).update(path=bad)
        elif surface == "bulk_update":
            original.path = bad
            TreeNode.objects.bulk_update([original], ["path"])
        else:
            original.path = bad
            original.save(**({"update_fields": ["path"]} if surface == "update_fields" else {}))
    assert TreeNode._base_manager.get(pk=1).path == "/000001/"
    assert not TreeNode._base_manager.filter(pk=3).exists()


@pytest.mark.contract("WRT.lineage-instance", "WRT.lineage-update", "WRT.lineage-gate")
@pytest.mark.parametrize("model", [TreeNode, TreeProxy, TreeChild])
@pytest.mark.parametrize("surface", ["save", "update"])
def test_parent_scope_and_unwritten_children_validate(policy, model, surface):
    with sudo(reason="parent consistency"):
        root = node(1, model=model, space=1)
        child = node(2, root)
        dest = node(3, space=1)
        rows = model.objects.filter(pk=1)
        for values in (
            {"parent_id": 3},
            {"space": 2},
            {"path": ""},
            {"parent_id": 3, "path": dest.path + root.path[1:]},
        ):
            with pytest.raises(LineageValidationError):
                if surface == "update":
                    rows.update(**values)
                else:
                    row = model._base_manager.get(pk=1)
                    for name, value in values.items():
                        setattr(row, name, value)
                    row.save(update_fields=list(values))
        assert TreeNode._base_manager.get(pk=child.pk).path == child.path
        # Empty paths are allowed on any leaf write, including inherited models.
        TreeNode.objects.filter(pk=child.pk).update(path="")
        rows.update(path="")
        assert model._base_manager.get(pk=1).path == ""


@pytest.mark.contract("WRT.lineage-bulk-update", "WRT.lineage-update")
def test_partial_expression_rewrite_rolls_back_and_complete_move_succeeds(policy):
    with sudo(reason="subtree rewrite"):
        root = node(1)
        child = node(2, root)
        grandchild = node(3, child)
        dest = node(4)
        with pytest.raises(LineageValidationError):
            move(TreeNode.objects.filter(pk__in=[1, 2]), root, dest)
        assert TreeNode._base_manager.get(pk=1).parent_id is None
        assert move(TreeNode.objects, root, dest) == 3
        assert TreeNode._base_manager.get(pk=3).path == dest.path + grandchild.path[1:]


@pytest.mark.contract("WRT.lineage-parent-delete", "ENF.disabled-lineage")
@pytest.mark.parametrize("mode", ["actor", "sudo", "system", "disabled"])
@pytest.mark.parametrize("queryset", [False, True])
def test_set_null_parent_delete_fails_closed(policy, mode, queryset):
    install_schema("""definition auth/user {}
    definition tree/nullable {
     relation lineage: tree/nullable // rebac:lineage={"path":"path","parent":"parent","width":6}
     permission read = authenticated
     permission write = authenticated
     permission delete = authenticated
    }""")
    with sudo(reason="delete world"):
        alice, _ = people()
        root = TreeNullable.objects.create(pk=1, path="/000001/")
        TreeNullable.objects.create(pk=2, parent=root, path="/000001/000002/")
    scope = {
        "actor": actor_context(subject(alice)),
        "sudo": sudo(reason="delete"),
        "system": system_context(reason="delete"),
        "disabled": override_settings(REBAC_ENABLED=False),
    }[mode]
    with scope, pytest.raises(LineageValidationError):
        (TreeNullable.objects.filter(pk=1) if queryset else root).delete()
    assert TreeNullable._base_manager.count() == 2
    assert TreeNullable._base_manager.get(pk=2).parent_id == 1


@pytest.mark.contract("WRT.lineage-squatting", "WRT.lineage-bulk-create")
def test_future_path_squatting_and_bad_segments_cannot_be_materialized(policy):
    with sudo(reason="no squatting"):
        with pytest.raises(LineageValidationError):
            TreeNode.objects.create(path="/000002/")
        root = TreeNode.objects.create(pk=2)
        root.path = "/000002/"
        root.save(update_fields=["path"])
        node(3, root)
    install_schema(SCHEMA.replace(BINDING, BINDING[:-1] + ',"segment":"serial"}'))
    with sudo(reason="explicit segments"):
        for serial in (-1, 1000000):
            with pytest.raises(LineageValidationError):
                TreeNode.objects.create(pk=10, serial=serial)
        explicit = TreeNode.objects.create(pk=11, serial=42, path="/000042/")
        assert explicit.path == "/000042/"


@pytest.mark.contract("ENF.disabled-lineage")
def test_disabled_permissions_are_open_without_disabling_validation(policy, settings):
    with sudo(reason="unenforced world"):
        alice, bob = people()
        root = node(1, owner=alice)
    assert allowed(policy, subject(bob)) == set()
    settings.REBAC_ENABLED = False
    assert allowed(policy, subject(bob)) == {"1"}
    assert list(TreeNode.objects.values_list("pk", flat=True)) == [1]
    assert policy.has_access(subject=subject(bob), action="lineal", resource=ref(root))


@pytest.mark.contract("WRT.lineage-gate", "WRT.lineage-instance", "WRT.lineage-bulk-update")
def test_actor_expressions_and_unchanged_bulk_update_share_projection(policy):
    with sudo(reason="expression world"):
        alice, _ = people()
        row = node(1, owner=alice)
    row.path = Concat(Value("/"), Value("000001/"))
    row.with_actor(subject(alice)).save(update_fields=["path"])
    assert row.path == "/000001/"
    assert TreeNode.objects.with_actor(subject(alice)).bulk_update([row], ["path"]) == 1


@pytest.mark.contract("WRT.lineage-instance", "WRT.lineage-bulk-create")
@pytest.mark.parametrize("surface", ["save", "bulk_create"])
def test_assigned_parent_is_locked_before_insert(policy, surface):
    from django.test.utils import CaptureQueriesContext

    with sudo(reason="parent lock"):
        parent = node(1)
        child = TreeNode(pk=2, parent=parent, path=parent.path + "000002/")
        with CaptureQueriesContext(connection) as captured:
            if surface == "save":
                child.save()
            else:
                TreeNode.objects.bulk_create([child])
    statements = [q["sql"] for q in captured.captured_queries]
    insert = next(
        i
        for i, sql in enumerate(statements)
        if sql.startswith("INSERT INTO") and "spec_app_treenode" in sql
    )
    if connection.features.has_select_for_update:
        assert any(
            "FOR UPDATE" in sql and "spec_app_treenode" in sql for sql in statements[:insert]
        )
    else:
        assert any("SELECT" in sql and "spec_app_treenode" in sql for sql in statements[:insert])


@pytest.mark.contract("WRT.lineage-update", "WRT.lineage-gate")
@pytest.mark.parametrize("actor_write", [False, True], ids=["sudo", "actor"])
def test_large_move_writes_key_batches_and_validates_final_tree(policy, actor_write):
    # Adapted from the independent large-move probes. One root plus 33,000
    # children crosses SQLite's 32,766 parameter limit even for a sudo move.
    binding = '{"path":"path","parent":"parent","width":6}'
    install_schema(
        SCHEMA.replace(BINDING, binding).replace(
            "permission write = base", "permission write = lineal"
        ),
        backend=policy,
    )
    count = 33000
    with sudo(reason="large move fixture"):
        alice, _ = people()
        rows = [TreeNode(pk=1, path="/000001/", owner=alice)]
        rows.extend(
            TreeNode(pk=pk, parent_id=1, path=f"/000001/{pk:06d}/") for pk in range(2, count + 2)
        )
        dest = TreeNode(pk=count + 2, path=f"/{count + 2:06d}/", owner=alice)
        rows.append(dest)
        TreeNode._base_manager.bulk_create(rows, batch_size=2000)
    source = TreeNode.objects.with_actor(subject(alice)) if actor_write else TreeNode.objects
    statements = []

    def capture(execute, sql, params, many, context):
        if sql.startswith("UPDATE") and "spec_app_treenode" in sql:
            statements.append(len(params or ()))
        return execute(sql, params, many, context)

    with (
        connection.execute_wrapper(capture),
        nullcontext() if actor_write else sudo(reason="large move"),
    ):
        assert move(source, rows[0], dest) == count + 1
    assert len(statements) > 1
    assert max(statements) < 32766
    assert (
        TreeNode._base_manager.filter(path__startswith=dest.path + "000001/").count() == count + 1
    )
    assert TreeNode._base_manager.get(pk=1).parent_id == dest.pk
    assert TreeNode._base_manager.get(pk=count + 1).path == dest.path + f"000001/{count + 1:06d}/"


@pytest.mark.contract(
    "WRT.lineage-squatting", "WRT.lineage-instance", "WRT.lineage-bulk-create", "WRT.lineage-update"
)
@pytest.mark.parametrize(
    "bad",
    [
        "1/",
        "0000001/",
        "/",
        "//000001/",
        "/000001//000002/",
        "000001",
        "000001//",
        "/000001/a/",
        "/\uff10\uff10\uff10\uff10\uff10\uff11/",
        "/١٢٣٤٥٦/",
        "/000001/000002_",
        "/999999/" * 40,
        "000001/",
    ],
)
@pytest.mark.parametrize(
    "surface", ["save", "update", "base_update", "bulk_create", "base_bulk_create"]
)
def test_malformed_paths_refused_on_all_owned_surfaces(policy, bad, surface):
    with sudo(reason="path shape"):
        row = node(1)
        # PostgreSQL's bounded column can reject the UPDATE before read-back.
        refused = (
            (LineageValidationError, DataError)
            if len(bad) > 255 and surface in {"update", "base_update"}
            else LineageValidationError
        )
        with pytest.raises(refused):
            if surface == "save":
                row.path = bad
                row.save(update_fields=["path"])
            elif surface in {"update", "base_update"}:
                manager = TreeNode._base_manager if surface == "base_update" else TreeNode.objects
                manager.filter(pk=1).update(path=bad)
            else:
                manager = (
                    TreeNode._base_manager if surface == "base_bulk_create" else TreeNode.objects
                )
                manager.bulk_create([TreeNode(pk=2, path=bad)])
    assert list(TreeNode._base_manager.values_list("pk", "path")) == [(1, "/000001/")]


@pytest.mark.contract("WRT.lineage-gate", "WRT.lineage-instance", "WRT.lineage-update")
@pytest.mark.parametrize("model", [TreeNode, TreeProxy, TreeChild])
@pytest.mark.parametrize("surface", ["save", "update"])
def test_inherited_actor_moves_gate_descendants(policy, model, surface):
    with sudo(reason="inherited writes"):
        alice, bob = people()
        root = node(1, model=model, owner=alice)
        child = node(2, root, owner=bob)
        dest = node(3, owner=alice)
        leaf = node(4, model=model, owner=alice)
    if surface == "save":
        root.path, root.parent = dest.path + root.path[1:], dest
        with pytest.raises(PermissionDenied):
            root.with_actor(subject(alice)).save()
        leaf.path, leaf.parent = dest.path + leaf.path[1:], dest
        leaf.with_actor(subject(alice)).save()
    else:
        with pytest.raises(PermissionDenied):
            model.objects.with_actor(subject(alice)).filter(pk=root.pk).update(path="", parent=None)
        model.objects.with_actor(subject(alice)).filter(pk=leaf.pk).update(
            path=dest.path + leaf.path[1:], parent=dest
        )
    assert TreeNode._base_manager.get(pk=child.pk).path == child.path
    assert TreeNode._base_manager.get(pk=leaf.pk).parent_id == dest.pk


@pytest.mark.contract("WRT.lineage-instance", "WRT.lineage-bulk-create")
@pytest.mark.parametrize("model", [TreeNode, TreeProxy, TreeChild])
def test_inherited_creates_validate_the_identity_django_writes(policy, model):
    with sudo(reason="inherited creation"):
        with pytest.raises(LineageValidationError):
            model(pk=1, path="/000002/").save()
        row = model(pk=1, path="/000001/")
        row.save()
        row.path = F("path")
        row.save(update_fields=["path"])
        row.path = "/invalid/"
        row.name = "renamed"
        row.save(update_fields=["name"])
    assert TreeNode._base_manager.get(pk=1).path == "/000001/"


@pytest.mark.contract("WRT.lineage-bulk-update", "WRT.lineage-update")
@pytest.mark.parametrize("base", [False, True])
def test_bulk_update_rolls_back_earlier_batches(policy, base):
    with sudo(reason="atomic batches"):
        first, second = node(1), node(2)
        manager = TreeNode._base_manager if base else TreeNode.objects
        first.path, second.path = "", "/bad/"
        with pytest.raises(LineageValidationError):
            manager.bulk_update([first, second], ["path"], batch_size=1)
    assert list(TreeNode._base_manager.order_by("pk").values_list("path", flat=True)) == [
        "/000001/",
        "/000002/",
    ]


@pytest.mark.contract("WRT.lineage-gate", "WRT.lineage-bulk-create")
@pytest.mark.parametrize("base", [False, True])
def test_insert_cannot_graft_above_existing_rows(policy, base):
    install_schema(SCHEMA.replace(BINDING, BINDING[:-1] + ',"segment":"serial"}'))
    with sudo(reason="graft witness"):
        alice, bob = people()
        root = TreeNode.objects.create(pk=1, serial=1, path="/000001/", owner=bob)
        TreeNode.objects.create(pk=2, serial=2, path="/000001/000002/", parent=root, owner=bob)
    manager = TreeNode._base_manager if base else TreeNode.objects
    with actor_context(subject(alice)):
        with pytest.raises(PermissionDenied):
            manager.bulk_create([TreeNode(pk=3, serial=1, path=root.path, owner=alice)])
        manager.bulk_create([TreeNode(pk=3, serial=3, path="/000003/", owner=alice)])
    assert allowed(policy, subject(alice)) == {"3"}


@pytest.mark.contract("WRT.lineage-instance", "WRT.lineage-bulk-create")
@pytest.mark.parametrize("column", ["path", "space", "parent_id", "serial"])
@pytest.mark.parametrize("base", [False, True])
def test_bulk_create_refuses_unresolved_lineage_values(policy, column, base):
    install_schema(SCHEMA.replace(BINDING, BINDING[:-1] + ',"segment":"serial"}'))
    row = TreeNode(pk=1)
    setattr(row, column, Value("" if column == "path" else None))
    with sudo(reason="unresolved insert"), pytest.raises(LineageValidationError):
        (TreeNode._base_manager if base else TreeNode.objects).bulk_create([row])
    assert not TreeNode._base_manager.exists()


@pytest.mark.contract("WRT.lineage-parent-delete", "ENF.disabled-lineage")
@pytest.mark.parametrize(
    "operation",
    [
        models.SET_DEFAULT,
        models.SET(None),
        models.DO_NOTHING,
        models.DB_SET_NULL,
        models.DB_SET_DEFAULT,
        models.DB_CASCADE,
    ],
)
def test_parent_delete_handlers_preserve_valid_data(policy, monkeypatch, operation):
    # Patch only Django's delete owner; DB actions remain the migrated CASCADE.
    # A surviving descendant must be rejected, or collected by the ORM.
    with sudo(reason="delete options"):
        root = node(1)
        node(2, root)
        monkeypatch.setattr(TreeNode._meta.get_field("parent").remote_field, "on_delete", operation)
        if operation is models.DB_CASCADE:
            root.delete()
            assert not TreeNode._base_manager.exists()
        else:
            with pytest.raises(LineageValidationError):
                root.delete()
            assert TreeNode._base_manager.count() == 2


@pytest.mark.contract("WRT.lineage-instance", "WRT.lineage-bulk-create")
@pytest.mark.parametrize("surface", ["save", "bulk_create"])
def test_nonempty_child_of_empty_parent_and_scope_mismatch_refused(policy, surface):
    with sudo(reason="parent invariants"):
        parent = TreeNode.objects.create(pk=1, space=1)
        for values in ({"space": 1, "path": "/000001/000002/"}, {"space": 2, "path": ""}):
            child = TreeNode(pk=2, parent=parent, **values)
            with pytest.raises(LineageValidationError):
                if surface == "save":
                    child.save()
                else:
                    TreeNode.objects.bulk_create([child])
    assert TreeNode._base_manager.count() == 1


@pytest.mark.contract("WRT.lineage-squatting", "SCHEMA.lineage-model")
@pytest.mark.parametrize("path", ["/a/", "/2"], ids=["letters", "missing_delimiter"])
def test_unencoded_paths_cannot_seed_future_grants(policy, path):
    field = TreeNode._meta.get_field("path")
    changed = copy.copy(field)
    changed.db_collation = "nocase"
    nocase = connection.vendor == "sqlite" and path == "/a/"
    if nocase:
        with connection.schema_editor() as editor:
            editor.alter_field(TreeNode, field, changed)
    try:
        with sudo(reason="path actors"):
            alice, _ = people()
        with pytest.raises(LineageValidationError):
            TreeNode(pk=1, path=path, owner=alice).with_actor(subject(alice)).save()
        assert not TreeNode._base_manager.exists()
    finally:
        if nocase:
            with connection.schema_editor() as editor:
                editor.alter_field(TreeNode, changed, field)


@pytest.mark.contract("WRT.lineage-bulk-update", "WRT.lineage-gate")
def test_unchanged_actor_bulk_update(policy):
    with sudo(reason="unchanged bulk write"):
        alice, _ = people()
        row = node(1, owner=alice)
    assert TreeNode.objects.with_actor(subject(alice)).bulk_update([row], ["path"]) == 1
    assert TreeNode._base_manager.get(pk=row.pk).path == row.path


@pytest.mark.contract("WRT.lineage-gate", "WRT.lineage-update")
@pytest.mark.parametrize("column", ["path", "space", "name", "owner"])
def test_base_manager_checks_old_and_new_subtrees(policy, column):
    binding = BINDING[:-1] + ',"segment":"serial"}'
    if column in {"name", "owner"}:
        binding = binding.replace('["space","zone"]', f'["{column}"]')
    schema = SCHEMA.replace(BINDING, binding).replace(
        "permission base = (owner + viewer)", "permission base = viewer"
    )
    install_schema(schema, backend=policy)
    with sudo(reason="both subtrees"):
        alice, bob = people()
        victim = TreeNode.objects.create(
            pk=1, serial=1, path="/000001/", owner=bob, space=1, name="other"
        )
        child = TreeNode.objects.create(
            pk=2,
            serial=2,
            path=victim.path + "000002/",
            parent=victim,
            owner=bob,
            space=1,
            name="other",
        )
        mine = TreeNode.objects.create(
            pk=3,
            serial=3 if column == "path" else 1,
            path="/000003/" if column == "path" else victim.path,
            owner=alice,
            space=2 if column == "space" else 1,
            name="mine" if column == "name" else "other",
        )
    policy.write_relationships([RelationshipTuple(ref(mine), "viewer", subject(alice))])
    with actor_context(subject(alice)):
        destination = {column: getattr(victim, column)}
        if column == "path":
            destination["serial"] = 1
        # There are no children in the old subtree: this refusal proves that
        # the proposed subtree is gated even through the unscoped base manager.
        with pytest.raises(PermissionDenied):
            TreeNode._base_manager.filter(pk=mine.pk).update(**destination)
    with sudo(reason="old subtree witness"):
        dependent = TreeNode.objects.create(
            pk=4,
            serial=4,
            path=mine.path + "000004/",
            parent=mine,
            space=mine.space,
            name=mine.name,
            owner=mine.owner,
        )
    with actor_context(subject(alice)):
        # An empty destination cannot hide the old descendant's write gate.
        with pytest.raises(PermissionDenied):
            TreeNode._base_manager.filter(pk=mine.pk).update(
                **{column: {"path": "", "space": None, "name": "empty", "owner": None}[column]}
            )
    assert TreeNode._base_manager.get(pk=mine.pk).path == mine.path
    assert not policy.has_access(subject=subject(alice), action="lineal", resource=ref(child))
    assert policy.has_access(subject=subject(alice), action="lineal", resource=ref(dependent))


@pytest.mark.contract("WRT.lineage-gate", "WRT.lineage-instance", "WRT.lineage-update-fields")
@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("column", ["space", "owner_id", "parent_id"])
def test_actor_scope_and_parent_expressions_use_database_projection(policy, column, partial):
    if column == "owner_id":
        binding = BINDING.replace('["space","zone"]', '["owner"]')
        install_schema(SCHEMA.replace(BINDING, binding), backend=policy)
    with sudo(reason="expression columns"):
        alice, _ = people()
        root = node(1, owner=alice)
        child = node(2, root, owner=alice)
    original = getattr(child, column)
    setattr(child, column, F(column))
    child.with_actor(subject(alice)).save(update_fields=[column] if partial else None)
    assert getattr(child, column) == original
    assert getattr(TreeNode._base_manager.get(pk=child.pk), column) == original


@pytest.mark.contract("WRT.lineage-update")
def test_materialization_and_parent_move_serialize(policy):
    # Two independent Django connections reproduce a path-only materialization
    # racing a move whose captured keys still omit the empty-path child.
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL concurrent writers")
    with sudo(reason="concurrent tree"):
        alice, _ = people()
        old = node(1, owner=alice)
        moved = node(2, old)
        destination = node(3)
        TreeNode._base_manager.create(pk=5, parent=moved)
    validated, release, attempted, finished = (threading.Event() for _ in range(4))
    errors = []

    def materialize():
        from django.db import connection as own

        try:
            with sudo(reason="materialize child"), transaction.atomic():
                TreeNode.objects.filter(pk=5).update(path="/000001/000002/000005/")
                validated.set()
                assert release.wait(30)
        except BaseException as error:
            errors.append(error)
            validated.set()
        finally:
            own.close()

    def reparent():
        from django.db import connection as own

        def capture(execute, sql, params, many, context):
            if "FOR UPDATE" in sql and "spec_app_treenode" in sql:
                attempted.set()
            return execute(sql, params, many, context)

        try:
            with own.execute_wrapper(capture), sudo(reason="move parent"):
                move(TreeNode.objects, moved, destination)
        except BaseException as error:
            errors.append(error)
        finally:
            finished.set()
            own.close()

    first = threading.Thread(target=materialize)
    second = threading.Thread(target=reparent)
    first.start()
    try:
        assert validated.wait(30)
        assert not errors
        second.start()
        assert attempted.wait(30)
        # On the old implementation T2 commits here; with parent locking it
        # waits for T1. This timeout only arranges the race, not a speed claim.
        finished.wait(2)
    finally:
        release.set()
        first.join(30)
        if second.ident is not None:
            second.join(30)
    assert not first.is_alive() and not second.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], LineageValidationError), errors
    child = TreeNode._base_manager.get(pk=5)
    parent = TreeNode._base_manager.get(pk=2)
    assert child.path == parent.path + "000005/"
    # A fresh retry captures both rows and removes the old ancestor's grant.
    with sudo(reason="retry complete move"):
        move(TreeNode.objects, parent, destination)
    assert not policy.has_access(subject=subject(alice), action="lineal", resource=ref(child))


@pytest.mark.contract("WRT.lineage-parent-delete", "SCHEMA.W020")
@pytest.mark.parametrize("bypass", [False, True])
def test_scope_owner_delete_validates_combined_proposed_tree(policy, bypass):
    binding = BINDING.replace('["space","zone"]', '["partition"]')
    schema = (
        SCHEMA.replace(BINDING, binding)
        + "\ndefinition tree/scope { permission delete = authenticated }"
    )
    install_schema(schema, backend=policy)
    with sudo(reason="scope deletion fixture"):
        alice, _ = people()
        scope = TreeScope.objects.create()
        parent = None
        for pk in range(1, 5):
            parent = node(pk, parent, owner=alice, partition=scope)
    with sudo(reason="scope deletion") if bypass else actor_context(subject(alice)):
        scope.delete()
    assert TreeNode._base_manager.filter(partition__isnull=True).count() == 4
    assert TreeNode._base_manager.get(pk=4).path == "/000001/000002/000003/000004/"


@pytest.mark.contract("WRT.lineage-parent-delete", "WRT.lineage-update")
def test_scope_delete_serializes_with_leaf_move(policy):
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL concurrent writers")
    binding = BINDING.replace('["space","zone"]', '["partition"]')
    install_schema(
        SCHEMA.replace(BINDING, binding)
        + "\ndefinition tree/scope { permission delete = authenticated }",
        backend=policy,
    )
    with sudo(reason="scope race fixture"):
        old, new = TreeScope.objects.create(), TreeScope.objects.create()
        root = node(1, partition=old)
        parent = node(2, root, partition=old)
        node(3, parent, partition=old)
        destination = node(10, partition=new)
    old_key = old.pk
    paused, release, attempted, finished = (threading.Event() for _ in range(4))
    errors, counts = {}, []

    def delete_scope():
        from django.db import connection as own

        def pause(execute, sql, params, many, context):
            if sql.startswith("UPDATE") and "spec_app_treenode" in sql and "partition_id" in sql:
                paused.set()
                assert release.wait(15)
            return execute(sql, params, many, context)

        try:
            with own.execute_wrapper(pause), sudo(reason="delete scope"):
                old.delete()
        except BaseException as error:
            errors["delete"] = error
        finally:
            paused.set()
            own.close()

    def move_leaf():
        from django.db import connection as own

        def capture(execute, sql, params, many, context):
            if "FOR UPDATE" in sql and "spec_app_treenode" in sql:
                attempted.set()
            return execute(sql, params, many, context)

        try:
            with own.execute_wrapper(capture), sudo(reason="move leaf"):
                counts.append(
                    TreeNode.objects.filter(pk=3, partition_id=old_key).update(
                        path="/000010/000003/", parent=destination, partition=new
                    )
                )
        except BaseException as error:
            errors["move"] = error
        finally:
            finished.set()
            own.close()

    first = threading.Thread(target=delete_scope)
    second = threading.Thread(target=move_leaf)
    first.start()
    try:
        assert paused.wait(15)
        assert not errors
        second.start()
        assert attempted.wait(15)
        # Arrange the overlap: the mover must wait for the collector's row lock.
        blocked = not finished.wait(1)
    finally:
        release.set()
        first.join(30)
        if second.ident is not None:
            second.join(30)
    assert not first.is_alive() and not second.is_alive()
    assert not errors, errors
    leaf = TreeNode._base_manager.get(pk=3)
    parent = TreeNode._base_manager.get(pk=leaf.parent_id)
    assert leaf.partition_id == parent.partition_id, (counts, leaf.parent_id, parent.partition_id)
    assert leaf.path == parent.path + "000003/"
    assert blocked and counts == [0]
    assert leaf.parent_id == 2 and leaf.partition_id is None


@pytest.mark.contract("WRT.lineage-update", "WRT.lineage-gate")
@pytest.mark.parametrize("base", [False, True], ids=["scoped", "base"])
def test_actor_move_with_three_expression_columns_fits_parameter_budget(policy, base):
    install_schema(
        SCHEMA.replace("permission write = base", "permission write = lineal"), backend=policy
    )
    count = 6000
    with sudo(reason="three expression fixture"):
        alice, _ = people()
        rows = [TreeNode(pk=1, path="/000001/", owner=alice, space=1, zone=1)]
        rows.extend(
            TreeNode(pk=pk, parent_id=1, path=f"/000001/{pk:06d}/", space=1, zone=1)
            for pk in range(2, count + 1)
        )
        destination = TreeNode(
            pk=count + 1, path=f"/{count + 1:06d}/", owner=alice, space=1, zone=1
        )
        TreeNode._base_manager.bulk_create([*rows, destination], batch_size=2000)
    updates, children = [], []

    def capture(execute, sql, params, many, context):
        if "spec_app_treenode" in sql:
            if sql.startswith("UPDATE"):
                updates.append(len(params or ()))
            elif (
                updates
                and sql.startswith("SELECT")
                and f"{connection.ops.quote_name('parent_id')} IN" in sql
            ):
                children.append(sql)
        return execute(sql, params, many, context)

    source = TreeNode._base_manager if base else TreeNode.objects.with_actor(subject(alice))
    with actor_context(subject(alice)), connection.execute_wrapper(capture):
        assert move(source, rows[0], destination, zone=F("zone")) == count
    assert len(updates) > 1 and max(updates) <= 32766
    if connection.features.has_select_for_update:
        assert children and all("FOR UPDATE" in sql and "ORDER BY" in sql for sql in children)
    assert (
        TreeNode._base_manager.filter(path__startswith=destination.path + "000001/", zone=1).count()
        == count
    )
    assert TreeNode._base_manager.get(pk=1).parent_id == destination.pk


@pytest.mark.contract("WRT.lineage-update", "ENF.disabled-lineage")
@pytest.mark.parametrize("mode", ["actor", "sudo", "system", "disabled"])
@pytest.mark.parametrize("base", [False, True])
@pytest.mark.parametrize("key", ["id", "serial"])
def test_lineage_keys_cannot_be_reassigned(policy, monkeypatch, mode, base, key):
    if key == "serial":
        monkeypatch.setattr(TreeNode._meta, "rebac_id_attr", "serial", raising=False)
        install_schema(SCHEMA, backend=policy)
    with sudo(reason="immutable identity"):
        alice, _ = people()
        TreeNode.objects.create(pk=1, serial=1, path="/000001/", owner=alice)
    contexts = {
        "actor": actor_context(subject(alice)),
        "sudo": sudo(reason="identity write"),
        "system": system_context(reason="identity write"),
        "disabled": override_settings(REBAC_ENABLED=False),
    }
    with contexts[mode], pytest.raises(LineageValidationError):
        (TreeNode._base_manager if base else TreeNode.objects).filter(pk=1).update(**{key: 999})
    assert TreeNode._base_manager.get(pk=1).serial == 1


@pytest.mark.contract("WRT.lineage-bulk-create", "ENF.disabled-lineage")
@pytest.mark.parametrize("mode", ["actor", "sudo", "system", "disabled"])
@pytest.mark.parametrize("base", [False, True])
def test_conflict_updates_require_returned_keys(policy, monkeypatch, mode, base):
    with sudo(reason="upsert fixture"):
        alice, _ = people()
        node(1, owner=alice)
    monkeypatch.setattr(type(connection.features), "can_return_rows_from_bulk_insert", False)
    contexts = {
        "actor": actor_context(subject(alice)),
        "sudo": sudo(reason="upsert"),
        "system": system_context(reason="upsert"),
        "disabled": override_settings(REBAC_ENABLED=False),
    }
    with contexts[mode], pytest.raises(LineageValidationError, match="returned row keys"):
        (TreeNode._base_manager if base else TreeNode.objects).bulk_create(
            [TreeNode(pk=1, path="/000001/", owner=alice)],
            update_conflicts=True,
            update_fields=["path"],
            unique_fields=["pk"],
        )
    assert TreeNode._base_manager.get(pk=1).path == "/000001/"


@pytest.mark.contract("WRT.lineage-instance")
def test_unchanged_full_save_does_not_lock_parent_or_validate_children(policy):
    locked_keys = []

    def capture(execute, sql, params, many, context):
        if "SELECT" in sql and "FOR UPDATE" in sql and "spec_app_treenode" in sql:
            locked_keys.extend(params)
        return execute(sql, params, many, context)

    with sudo(reason="ordinary rename"):
        root = node(1)
        child = node(2, root)
        node(3, child)
        child.name = "renamed"
        with CaptureQueriesContext(connection) as captured, connection.execute_wrapper(capture):
            child.save()
    selects = [
        query["sql"]
        for query in captured.captured_queries
        if "SELECT" in query["sql"] and "spec_app_treenode" in query["sql"]
    ]
    assert not any('"parent_id" IN' in sql or "LEFT OUTER JOIN" in sql for sql in selects)
    # The backed-edge gate still owns locks on the saved row itself.
    assert set(locked_keys) <= {child.pk}
    assert TreeNode._base_manager.get(pk=child.pk).name == "renamed"
