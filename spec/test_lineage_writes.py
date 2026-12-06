"""Owned lineage writes validate data and gate the exact stored destination."""

import pytest
from django.db import IntegrityError
from django.db.models import Case, F, Value, When
from django.db.models.functions import Concat, Substr
from django.test import override_settings

from rebac import PermissionDenied, RelationshipTuple, actor_context, sudo, system_context
from rebac.errors import LineageValidationError
from rebac.testing import install_schema
from spec.app.models import TreeChild, TreeNode, TreeNullable, TreeProxy
from spec.test_lineage_backing import BINDING, SCHEMA, allowed, node, people, policy, ref, subject

pytestmark = pytest.mark.django_db(transaction=True)


def move(rows, moved, destination, *, space=None):
    new = destination.path + f"{moved.pk:06d}/"
    values = {
        "path": Concat(Value(new), Substr("path", len(moved.path) + 1)),
        "parent": Case(When(pk=moved.pk, then=Value(destination.pk)), default=F("parent")),
    }
    if space is not None:
        values["space"] = space
    return rows.filter(path__startswith=moved.path, space=moved.space).update(**values)


@pytest.mark.contract("WRT.lineage-gate", "WRT.lineage-update", "WRT.lineage-bulk-update")
@pytest.mark.parametrize("surface", ["update", "base", "bulk_update"])
def test_actor_move_is_one_database_computed_gate(policy, surface):
    with sudo(reason="move world"):
        alice, bob = people()
        root = node(1, owner=alice, space=1)
        child = node(2, root, owner=bob)
        dest = node(3, owner=bob, space=2)
    actor = subject(alice)
    original = list(TreeNode._base_manager.order_by("pk").values("pk", "path", "parent_id", "space"))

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
    assert list(TreeNode._base_manager.order_by("pk").values("pk", "path", "parent_id", "space")) == original
    policy.write_relationships([RelationshipTuple(ref(child), "viewer", actor)])
    assert write() == 2
    assert TreeNode._base_manager.get(pk=root.pk).parent_id == dest.pk
    assert TreeNode._base_manager.get(pk=child.pk).path == dest.path + child.path[1:]
    assert {"1", "2", "3"} <= allowed(policy, subject(bob))


@pytest.mark.contract("WRT.lineage-update-fields", "WRT.lineage-gate")
@pytest.mark.parametrize("variant", ["P1", "P2", "deferred"])
def test_partial_save_cannot_hide_the_stored_destination(policy, variant):
    # Explicit segments permit the review's two roots in different scopes.
    install_schema(SCHEMA.replace(BINDING, BINDING[:-1] + ',"segment":"serial"}'))
    with sudo(reason="partial save world"):
        alice, bob = people()
        victim = TreeNode.objects.create(pk=1, serial=1, path="/000001/", owner=bob, space=1)
        child = TreeNode.objects.create(pk=2, serial=2, path="/000001/000002/", parent=victim, owner=bob, space=1)
        mine = TreeNode.objects.create(pk=3, serial=1 if variant == "P2" else 3, path="/000001/" if variant == "P2" else "/000003/", owner=alice, space=2 if variant == "P2" else 1)
    original = TreeNode._base_manager.get(pk=mine.pk)
    rows = TreeNode._base_manager
    row = rows.only("path", "owner", "serial").get(pk=mine.pk) if variant == "deferred" else rows.get(pk=mine.pk)
    if variant == "P2":
        row.path, row.space = "/999999/", 1
        fields = ["space"]
    else:
        row.path = victim.path
        if variant == "P1":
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


@pytest.mark.contract("WRT.lineage-instance", "WRT.lineage-bulk-create", "WRT.lineage-update", "WRT.lineage-bulk-update", "WRT.lineage-squatting", "ENF.disabled-lineage")
@pytest.mark.parametrize("mode", ["actor", "sudo", "system", "disabled"])
@pytest.mark.parametrize("surface", ["save", "update_fields", "bulk_create", "base_create", "update", "base_update", "bulk_update"])
@pytest.mark.parametrize("bad", ["/000004/", "/2", None])
def test_invalid_paths_are_constraints_on_every_write(policy, mode, surface, bad):
    with sudo(reason="validation world"):
        alice, _ = people()
        original = node(1, owner=alice)
    actor = subject(alice)
    scope = {"actor": actor_context(actor), "sudo": sudo(reason="validation"), "system": system_context(reason="validation"), "disabled": override_settings(REBAC_ENABLED=False)}[mode]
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
        for values in ({"parent_id": 3}, {"space": 2}, {"path": ""}, {"parent_id": 3, "path": dest.path + root.path[1:]}):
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
    install_schema('''definition auth/user {}
    definition tree/nullable {
     relation lineage: tree/nullable // rebac:lineage={"path":"path","parent":"parent","width":6}
     permission read = authenticated
     permission write = authenticated
     permission delete = authenticated
    }''')
    with sudo(reason="delete world"):
        alice, _ = people()
        root = TreeNullable.objects.create(pk=1, path="/000001/")
        TreeNullable.objects.create(pk=2, parent=root, path="/000001/000002/")
    scope = {"actor": actor_context(subject(alice)), "sudo": sudo(reason="delete"), "system": system_context(reason="delete"), "disabled": override_settings(REBAC_ENABLED=False)}[mode]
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
    from django.db import connection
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
    insert = next(i for i, sql in enumerate(statements) if sql.startswith("INSERT INTO") and "spec_app_treenode" in sql)
    if connection.features.has_select_for_update:
        assert any("FOR UPDATE" in sql and "spec_app_treenode" in sql for sql in statements[:insert])
    else:
        assert any("SELECT" in sql and "spec_app_treenode" in sql for sql in statements[:insert])


@pytest.mark.contract("WRT.lineage-update")
def test_one_statement_with_chunked_parent_join_validation(policy):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    with sudo(reason="large statement"):
        TreeNode.objects.bulk_create([TreeNode(pk=pk) for pk in range(1, 5002)])
        with CaptureQueriesContext(connection) as captured:
            assert TreeNode.objects.update(path=F("path")) == 5001
    sql = [q["sql"] for q in captured.captured_queries]
    assert sum(query.startswith("UPDATE") for query in sql) == 1
    joined = [query for query in sql if "LEFT OUTER JOIN" in query and "spec_app_treenode" in query]
    assert len(joined) == 2
