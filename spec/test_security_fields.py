"""Field redaction agrees across selected, lazy and native-prefetched relations."""

import copy
import pickle
from contextlib import nullcontext
from io import StringIO

import pytest
from asgiref.sync import async_to_sync
from django.apps import apps
from django.contrib.contenttypes.fields import GenericForeignKeyDescriptor
from django.contrib.contenttypes.models import ContentType
from django.core import checks
from django.core.management import call_command
from django.db import connection
from django.db.models import FETCH_PEERS, Prefetch, prefetch_related_objects
from django.db.models.fields.related_descriptors import (
    ForwardManyToOneDescriptor,
    ReverseOneToOneDescriptor,
)
from django.forms import modelform_factory
from django.test.utils import CaptureQueriesContext
from rest_framework import serializers

from rebac import (
    ObjectRef,
    PermissionDenied,
    RelationshipTuple,
    SubjectRef,
    actor_context,
    backend,
    evaluator_scope,
    system_context,
    write_relationships,
)
from rebac.backends import reset_backend
from rebac.field_visibility import omitted_fields, redacted_fields
from rebac.models import SchemaPermission
from rebac.testing import install_schema
from spec.app.models import Doc, Folder, FolderProfile
from spec.security import security_world
from spec.surfaces.library import observation_scope


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("ENF.field-omit", "ENF.field-redacted-fields-pure")
def test_omitted_fields_public_accessor(django_assert_num_queries):
    zed = """
definition spec/person {}
definition spec/doc {
    relation viewer: spec/person
    relation secret: spec/person
    permission read = viewer
    permission read__folder = secret
}
"""
    with security_world(zed):
        actor = SubjectRef.of("spec/person", "1")
        with system_context(reason="security fixture"):
            folder = Folder.objects.create(pk=1)
            Doc.objects.create(pk=1, folder=folder)
        write_relationships([RelationshipTuple(ObjectRef("spec/doc", "1"), "viewer", actor)])
        with observation_scope():
            omitted = Doc.objects.with_actor(actor).on_field_deny("omit").get(pk=1)
            redacted = Doc.objects.with_actor(actor).on_field_deny("redact").get(pk=1)
        with django_assert_num_queries(0):
            assert omitted_fields(omitted) == frozenset({"folder"})
            assert redacted_fields(omitted) == frozenset({"folder"})
            assert omitted_fields(redacted) == frozenset()
            assert omitted_fields(Doc()) == frozenset()


ACTOR = SubjectRef.of("auth/user", "1")
OTHER = SubjectRef.of("auth/user", "2")
NATIVE_PATHS = (
    "lazy-fk",
    "lazy-one",
    "prefetch-fk",
    "prefetch-one",
    "lazy-reverse",
    "prefetch-reverse",
    "refresh",
    "chain",
    "lazy-generic",
    "prefetch-generic",
    "generic-chain",
)


def native_schema(path, gate="reader", related_read="authenticated"):
    reverse = path in {"lazy-reverse", "prefetch-reverse", "refresh"}
    field = f"permission read__{'folder' if reverse else 'parent'} = {gate}" if gate else ""
    return f"""
definition auth/user {{}}
definition spec/doc {{ permission read = authenticated }}
definition spec/folder {{
    relation reader: auth/user
    permission read = {"authenticated" if reverse else related_read}
    {"" if reverse else field}
}}
definition spec/folderprofile {{
    relation reader: auth/user
    permission read = {related_read if reverse else "authenticated"}
    {field if reverse else ""}
}}
"""


@pytest.fixture
def native_world():

    with security_world(native_schema("lazy-fk")):
        with system_context(reason="native relation field fixture"):
            Folder.objects.create(pk=3)
            folder_type = ContentType.objects.get_for_model(Folder)
            doc_type = ContentType.objects.get_for_model(Doc)
            for key in (1, 2):
                Folder.objects.create(pk=key, parent_id=3)
                Doc.objects.create(pk=key, folder_id=key, content_type=folder_type, object_id=key)
                Doc.objects.create(
                    pk=key + 10, parent_id=key, folder_id=key, content_type=doc_type, object_id=key
                )
                FolderProfile.objects.create(pk=key, folder_id=key, label=f"profile-{key}")
        write_relationships(
            [
                RelationshipTuple(ObjectRef(resource_type, "1"), "reader", ACTOR)
                for resource_type in ("spec/folder", "spec/folderprofile")
            ]
        )
        yield


def native_root(path, key=2):

    if path in {"lazy-reverse", "prefetch-reverse", "refresh"}:
        return Folder, key, "profile"
    if path in {"lazy-one", "prefetch-one"}:
        return FolderProfile, key, "folder"
    if path == "generic-chain":
        return Doc, key + 10, "generic_parent__folder"
    if path in {"lazy-generic", "prefetch-generic"}:
        return Doc, key, "generic_parent"
    return (
        Doc,
        key + 10 if path == "chain" else key,
        "parent__folder" if path == "chain" else "folder",
    )


def native_target(root, lookup):
    for part in lookup.split("__"):
        root = getattr(root, part, None)
        if root is None:
            break
    return root


def native_outcome(target, reverse):
    if target is None:
        return None
    return (
        target.pk,
        target.folder_id if reverse else target.parent_id,
        redacted_fields(target),
        omitted_fields(target),
        target.actor(),
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("ENF.native-to-one-field-reads", "ENF.refresh-keeps-redaction")
@pytest.mark.parametrize("path", NATIVE_PATHS)
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
def test_native_to_one_matches_selected(
    native_world, settings, path, mode, django_assert_num_queries
):

    settings.REBAC_FIELD_READ_MODE = mode
    reverse = path in {"lazy-reverse", "prefetch-reverse", "refresh"}
    for gate in ("nil", "reader", ""):
        install_schema(native_schema(path, gate))
        for key in (1, 2):
            model, pk, lookup = native_root(path, key)
            denied = gate == "nil" or (gate == "reader" and key == 2)
            expected = (
                None
                if reverse and denied
                else (
                    key,
                    None if denied else key if reverse else 3,
                    frozenset({"parent"}) if denied else frozenset(),
                    frozenset({"parent"}) if denied and mode == "omit" else frozenset(),
                    None,  # Native reached rows have no write/check actor pin in 0.50.2.
                )
            )
            selected_lookup = lookup.replace(
                "generic_parent", "parent" if path == "generic-chain" else "folder"
            )
            selected = model.objects.with_actor(ACTOR).select_related(selected_lookup).get(pk=pk)
            with django_assert_num_queries(0):
                assert native_outcome(native_target(selected, selected_lookup), reverse) == expected
            rows = model.objects.with_actor(ACTOR).filter(pk=pk)
            if path.startswith("prefetch"):
                rows = rows.prefetch_related(lookup)
            root = rows.get()
            if path == "refresh":
                root = selected
                root.refresh_from_db()
            # The carrying pin wins over a different ambient reader.
            with actor_context(OTHER):
                target = native_target(root, lookup)
            assert native_outcome(target, reverse) == expected
            with django_assert_num_queries(0):
                assert native_outcome(native_target(root, lookup), reverse) == expected
            if path.startswith("prefetch"):
                aliased = (
                    model.objects.with_actor(ACTOR)
                    .prefetch_related(Prefetch(lookup, to_attr="loaded_relation"))
                    .get(pk=pk)
                )
                with django_assert_num_queries(0):
                    assert native_outcome(aliased.loaded_relation, reverse) == expected


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("ENF.native-to-one-field-reads", "ENF.caller-prefetch-own-scope")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
def test_native_prefetch_actor_batches_and_explicit_scope(native_world, settings, mode):

    settings.REBAC_FIELD_READ_MODE = mode
    one = Doc.objects.with_actor(ACTOR).get(pk=1)
    other = Doc.objects.with_actor(OTHER).get(pk=1)
    prefetch_related_objects([one, other], "folder")
    assert one.folder.parent_id == 3
    assert one.folder.actor() is None
    assert other.folder.parent_id is None
    assert other.folder.actor() is None
    assert one.folder is not other.folder
    install_schema(native_schema("prefetch-reverse"))
    roots = [Folder.objects.with_actor(ACTOR).get(pk=2) for _ in range(2)]
    prefetch_related_objects(roots, "profile")
    assert all(getattr(root, "profile", None) is None for root in roots)
    install_schema(native_schema("lazy-fk"))
    explicit = (
        Doc.objects.with_actor(OTHER)
        .prefetch_related(Prefetch("folder", queryset=Folder.objects.with_actor(ACTOR)))
        .get(pk=1)
    )
    assert explicit.folder.parent_id == 3
    assert explicit.folder.actor() == ACTOR
    for consumer in ("list", "iterator", "aiterator"):
        rows = (
            Doc.objects.with_actor(ACTOR)
            .filter(pk__in=(1, 2))
            .order_by("pk")
            .prefetch_related("folder")
        )
        if consumer == "aiterator":

            async def collect(selected):
                return [row async for row in selected.aiterator(chunk_size=2)]

            loaded = async_to_sync(collect)(rows)
        else:
            loaded = list(rows.iterator(chunk_size=2) if consumer == "iterator" else rows)
        assert [row.folder.parent_id for row in loaded] == [3, None]
        assert all(row.folder.actor() is None for row in loaded)


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("ENF.native-to-one-field-reads", "ENF.sudo-pin-no-propagation")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
@pytest.mark.parametrize("loader", ["select_related", "rebac_select_related"])
def test_native_prefetch_from_selected_intermediate(native_world, settings, mode, loader):
    settings.REBAC_FIELD_READ_MODE = mode
    for consumer in ("list", "iterator", "aiterator"):
        rows = getattr(Doc.objects.with_actor(ACTOR).filter(pk=12), loader)("parent")
        rows = rows.prefetch_related("parent__folder")
        if consumer == "aiterator":

            async def collect(selected):
                return [row async for row in selected.aiterator(chunk_size=2)]

            loaded = async_to_sync(collect)(rows)
        else:
            loaded = list(rows.iterator(chunk_size=2) if consumer == "iterator" else rows)
        assert loaded[0].parent.actor() == (ACTOR if loader == "rebac_select_related" else None)
        assert loaded[0].parent.folder.actor() is None
        assert loaded[0].parent.folder.parent_id is None
    with actor_context(ACTOR):
        root = (
            Doc.objects.sudo(reason="native joined intermediate")
            .select_related("parent")
            .prefetch_related("parent__folder")
            .get(pk=12)
        )
    assert root.parent.actor() is None
    assert root.parent.folder.actor() is None
    assert root.parent.folder.parent_id == 3


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract(
    "ENF.native-to-one-field-reads", "ENF.sudo-pin-no-propagation", "COST.native-to-one-field-reads"
)
@pytest.mark.parametrize("path", NATIVE_PATHS)
@pytest.mark.parametrize("inside", [False, True])
def test_native_to_one_bypass_and_instance_sudo(
    native_world, settings, monkeypatch, tmp_path, path, inside, django_assert_num_queries
):

    settings.REBAC_FIELD_READ_MODE = "redact"
    source = tmp_path / "permissions.zed"
    source.write_text(native_schema(path))
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    call_command("rebac", "sync", stdout=StringIO(), stderr=StringIO())
    reset_backend()
    backend().schema()
    model, pk, lookup = native_root(path)
    reverse = path in {"lazy-reverse", "prefetch-reverse", "refresh"}
    with evaluator_scope() if inside else nullcontext():
        with actor_context(OTHER):
            sudoed = model.objects.sudo(reason="native bypass control").get(pk=pk)
            with system_context(reason="native system control"):
                system = model.objects.get(pk=pk)
            actorless = model._base_manager.get(pk=pk)
        allowed = model.objects.with_actor(ACTOR).on_field_deny("allow").get(pk=pk)
        for root in (sudoed, system, actorless, allowed):
            with (
                actor_context(ACTOR) if root is not actorless else nullcontext(),
                django_assert_num_queries(
                    2 if path in {"chain", "generic-chain", "refresh"} else 1
                ),
            ):
                if path == "refresh":
                    root.refresh_from_db()
                if path.startswith("prefetch"):
                    prefetch_related_objects([root], lookup)
                target = native_target(root, lookup)
                assert (target.folder_id if reverse else target.parent_id) == (2 if reverse else 3)
                assert target.actor() is None
        pinned = model.objects.with_actor(ACTOR).get(pk=pk).sudo(reason="instance only")
        target = native_target(pinned, lookup)
        if reverse:
            assert target is None
        else:
            assert target.parent_id is None
            assert target.actor() is None
            assert not target.is_sudo()


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("COST.native-to-one-field-reads", "ENF.native-to-one-field-reads")
@pytest.mark.parametrize("path", NATIVE_PATHS)
@pytest.mark.parametrize("inside", [False, True])
@pytest.mark.parametrize("gated", [False, True])
def test_native_to_one_statement_cost(
    native_world, settings, monkeypatch, tmp_path, record_property, path, inside, gated
):

    settings.REBAC_FIELD_READ_MODE = "redact"
    # Isolate field admission from the independently tested optional accelerators.
    settings.REBAC_ACTOR_PROFILES = False
    settings.REBAC_BOUNDED_WALK = False
    source = tmp_path / "permissions.zed"
    source.write_text(native_schema(path, "reader" if gated else ""))
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    call_command("rebac", "sync", stdout=StringIO(), stderr=StringIO())
    reset_backend()
    backend().schema()  # Warm only the compiled policy, not an admission.
    model, pk, lookup = native_root(path)
    with evaluator_scope() if inside else nullcontext():
        roots = (
            list(model.objects.with_actor(ACTOR).filter(pk__in=(1, 2)).order_by("pk"))
            if path.startswith("prefetch")
            else [model.objects.with_actor(ACTOR).get(pk=pk)]
        )
        with CaptureQueriesContext(connection) as queries:
            if path == "refresh":
                roots[0].refresh_from_db()
            if path.startswith("prefetch"):
                prefetch_related_objects(roots, lookup)
            targets = [native_target(root, lookup) for root in roots]
        reverse = path in {"lazy-reverse", "prefetch-reverse", "refresh"}
        for root, target in zip(roots, targets, strict=True):
            denied = gated and (root.pk != 1)
            if denied and reverse:
                assert target is None
            else:
                assert target.actor() is None
                assert ((target.folder_id if reverse else target.parent_id) is None) == denied
        data_reads = 2 if path in {"chain", "generic-chain", "refresh"} else 1
        validations = 0 if inside else 2 if path in {"chain", "generic-chain"} else 1
        assert len(queries) == data_reads + validations + int(gated), [q["sql"] for q in queries]
        record_property(
            "native_cost", f"{path}:data={data_reads},revision={validations},admission={int(gated)}"
        )


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("ENF.native-to-one-field-reads", "CONS.scope-policy-snapshot")
@pytest.mark.parametrize("inside", [False, True])
def test_native_to_one_validates_new_gate(native_world, settings, tmp_path, monkeypatch, inside):

    settings.REBAC_FIELD_READ_MODE = "redact"
    source = tmp_path / "permissions.zed"
    source.write_text(native_schema("lazy-fk", ""))
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    call_command("rebac", "sync", stdout=StringIO(), stderr=StringIO())
    reset_backend()
    with evaluator_scope() if inside else nullcontext():
        root = Doc.objects.with_actor(ACTOR).get(pk=2)
        read = SchemaPermission.objects.get(definition__resource_type="spec/folder", name="read")
        SchemaPermission.objects.create(
            definition=read.definition, name="read__parent", expression="nil"
        )
        assert root.folder.parent_id is None
        assert root.folder.actor() is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("ENF.native-to-one-field-reads", "ENF.caller-prefetch-own-scope")
def test_native_to_one_keeps_base_manager_row_visibility(native_world, settings):
    settings.REBAC_FIELD_READ_MODE = "redact"
    install_schema(native_schema("lazy-fk", related_read="nil"))
    assert (
        not backend()
        .check_access(subject=ACTOR, action="read", resource=ObjectRef("spec/folder", "2"))
        .allowed
    )
    for prefetch in (False, True):
        rows = Doc.objects.with_actor(ACTOR)
        if prefetch:
            rows = rows.prefetch_related("folder")
        root = rows.get(pk=2)
        assert root.folder.pk == 2
        assert root.folder.parent_id is None
        assert root.folder.actor() is None
    explicit = (
        Doc.objects.with_actor(ACTOR)
        .prefetch_related(Prefetch("folder", queryset=Folder.objects.with_actor(ACTOR)))
        .get(pk=2)
    )
    assert explicit.folder is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("COST.native-to-one-field-reads", "CONS.scope-policy-snapshot")
@pytest.mark.parametrize("inside", [False, True])
def test_native_prefetch_levels_share_schema_operation(
    native_world, settings, monkeypatch, tmp_path, record_property, inside
):
    settings.REBAC_FIELD_READ_MODE = "redact"
    settings.REBAC_ACTOR_PROFILES = False
    settings.REBAC_BOUNDED_WALK = False
    source = tmp_path / "permissions.zed"
    source.write_text(native_schema("chain"))
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    call_command("rebac", "sync", stdout=StringIO(), stderr=StringIO())
    reset_backend()
    backend().schema()
    with evaluator_scope() if inside else nullcontext():
        if inside:
            backend().schema()
        with CaptureQueriesContext(connection) as queries:
            root = Doc.objects.with_actor(ACTOR).prefetch_related("parent__folder").get(pk=12)
            assert root.parent.actor() is None
            assert root.parent.folder.actor() is None
            assert root.parent.folder.parent_id is None
        assert len(queries) == 4 + int(not inside), [q["sql"] for q in queries]
        record_property(
            "native_cost", f"prefetch-chain:data=3,revision={int(not inside)},admission=1"
        )


NATIVE_WRITE_SCHEMA = """
definition auth/user {}
definition spec/doc {
    relation writer: auth/user
    permission read = authenticated
    permission write = writer
    permission write__folder = writer
    permission read__folder = nil
}
definition spec/folder { permission read = authenticated }
definition spec/folderprofile { permission read = authenticated }
"""


def reached_doc(loader):
    rows = Doc.objects.with_actor(ACTOR)
    lookup = "generic_parent" if loader == "generic" else "parent"
    if loader == "select":
        rows = rows.select_related(lookup)
    elif loader == "prefetch":
        rows = rows.prefetch_related(lookup)
    return getattr(rows.get(pk=12), lookup)


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("ENF.native-redacted-save", "ENF.native-reader-write-separation")
@pytest.mark.parametrize("loader", ["lazy", "prefetch", "select", "generic"])
@pytest.mark.parametrize("save_path", ["save", "update-fields", "save-base"])
@pytest.mark.parametrize("assignment", ["id", "relation", "none"])
def test_relation_review_assigned_hidden_field_is_written(
    native_world, settings, loader, save_path, assignment
):
    settings.REBAC_FIELD_READ_MODE = "redact"
    install_schema(NATIVE_WRITE_SCHEMA)
    target = reached_doc(loader)
    assert target.folder_id is None and target.actor() is None
    with system_context(reason="native maintenance write"):
        assert target.check_access("write").allowed
        if assignment == "relation":
            target.folder = Folder._base_manager.get(pk=1)
        else:
            target.folder_id = None if assignment == "none" else 1
        if save_path == "save-base":
            target.save_base(update_fields=["folder_id"])
        elif save_path == "update-fields":
            target.save(update_fields=["folder_id"])
        else:
            target.save()
    assert Doc._base_manager.get(pk=2).folder_id == (None if assignment == "none" else 1)


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("ENF.native-redacted-save", "ENF.native-reader-write-separation")
@pytest.mark.parametrize("loader", ["lazy", "prefetch", "select", "generic"])
@pytest.mark.parametrize(
    "save_path",
    ["save", "update-fields", "save-base", "full-clean", "form", "serializer", "force-update"],
)
def test_relation_review_unassigned_hidden_field_is_never_written(
    native_world, settings, loader, save_path
):
    settings.REBAC_FIELD_READ_MODE = "redact"
    install_schema(NATIVE_WRITE_SCHEMA)
    target = reached_doc(loader)
    assert target.folder_id is None and target.actor() is None
    with system_context(reason="native maintenance label"):
        target.label = "changed"
        if save_path == "form":
            form = modelform_factory(Doc, fields=["label"])(
                data={"label": "changed"}, instance=target
            )
            assert form.is_valid(), form.errors
            form.save()
        elif save_path == "serializer":

            class LabelSerializer(serializers.ModelSerializer):
                class Meta:
                    model = Doc
                    fields = ("label",)

            serializer = LabelSerializer(target, data={"label": "changed"})
            assert serializer.is_valid(), serializer.errors
            serializer.save()
        elif save_path == "save-base":
            target.save_base(update_fields=["label", "folder_id"])
        elif save_path == "update-fields":
            target.save(update_fields=["label", "folder"])
        else:
            if save_path == "full-clean":
                # These nullable, blank=False fixture columns are unrelated to the edit.
                target.full_clean(exclude=["parent", "content_type", "object_id"])
            target.save(force_update=save_path == "force-update")
    stored = Doc._base_manager.get(pk=2)
    assert stored.label == "changed"
    assert stored.folder_id == 2


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("ENF.native-reader-write-separation", "ENF.native-redacted-save")
@pytest.mark.parametrize("loader", ["lazy", "prefetch", "select"])
def test_relation_review_system_context_compatibility(native_world, settings, loader):
    settings.REBAC_FIELD_READ_MODE = "redact"

    def load(model, pk, relation):
        rows = model.objects.with_actor(ACTOR)
        if loader == "select":
            rows = rows.select_related(relation)
        elif loader == "prefetch":
            rows = rows.prefetch_related(relation)
        return rows.get(pk=pk)

    with system_context(reason="native maintenance"):
        folder = load(Doc, 2, "folder").folder
        assert folder.parent_id is None and folder.actor() is None
        assert folder.check_access("write").allowed
        folder.parent_id = 1
        folder.save()
        assert Folder._base_manager.get(pk=2).parent_id == 1
        profile = load(Folder, 1, "profile").profile
        assert profile.actor() is None
        profile.label = "changed"
        profile.save()
        assert FolderProfile._base_manager.get(pk=1).label == "changed"
        children = list(folder.doc_set.order_by("pk"))
        assert children and all(child.actor() is None for child in children)
        deleted, _ = folder.delete()
        assert deleted >= 1
        assert not Folder._base_manager.filter(pk=2).exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract(
    "ENF.native-redacted-save", "ENF.native-reader-write-separation", "ENF.field-omit"
)
def test_relation_review_actor_gates_and_root_save_rule(native_world, settings):
    settings.REBAC_FIELD_READ_MODE = "redact"
    install_schema(NATIVE_WRITE_SCHEMA)
    target = reached_doc("lazy")
    assert target.folder_id is None and target.actor() is None
    target.folder_id = 1
    with actor_context(ACTOR), pytest.raises(PermissionDenied):
        target.save()
    assert Doc._base_manager.get(pk=2).folder_id == 2
    write_relationships([RelationshipTuple(ObjectRef("spec/doc", "2"), "writer", ACTOR)])
    with actor_context(ACTOR):
        target.save()
    assert Doc._base_manager.get(pk=2).folder_id == 1
    with system_context(reason="reset root save control"):
        Doc._base_manager.filter(pk=2).update(folder_id=2)
    root = Doc.objects.with_actor(ACTOR).get(pk=2)
    root.folder_id = 1
    root.save()  # Root-row policy remains the existing exclusion of redacted fields.
    assert Doc._base_manager.get(pk=2).folder_id == 2
    with pytest.raises(PermissionDenied):
        root.save(update_fields=["folder"])
    guarded = Doc.objects.with_actor(ACTOR).rebac_select_related("parent").get(pk=12).parent
    assert guarded.actor() == ACTOR
    guarded.folder_id = 1
    with system_context(reason="guarded pin still wins"), pytest.raises(PermissionDenied):
        guarded.save(update_fields=["folder"])


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("ENF.native-to-one-field-reads", "ENF.native-reader-write-separation")
@pytest.mark.parametrize(
    "origin",
    [
        "base",
        "built",
        "copy",
        "deepcopy",
        "pickle",
        "reached-copy",
        "reached-pickle",
        "bypass-copy",
        "bypass-pickle",
    ],
)
@pytest.mark.parametrize("lookup", ["folder", "generic_parent"])
def test_relation_review_actorless_uses_ambient_reader(native_world, settings, origin, lookup):
    settings.REBAC_FIELD_READ_MODE = "redact"
    for load in ("lazy", "prefetch", "peers"):
        rows = Doc.objects.with_actor(ACTOR)
        if load == "peers":
            rows = rows.fetch_mode(FETCH_PEERS)
        if origin == "base":
            root = Doc._base_manager.get(pk=1)
        elif origin == "built":
            root = Doc(
                pk=1,
                folder_id=1,
                content_type_id=ContentType.objects.get_for_model(Folder).pk,
                object_id=1,
            )
        else:
            if origin.startswith("reached"):
                root = rows.get(pk=11).parent
            elif origin.startswith("bypass"):
                root = rows.sudo(reason="serialization boundary").get(pk=1)
            else:
                root = rows.get(pk=1)
            root = (
                pickle.loads(pickle.dumps(root))
                if "pickle" in origin
                else copy.deepcopy(root)
                if origin == "deepcopy"
                else copy.copy(root)
            )
        assert root.actor() is None
        with actor_context(OTHER):
            if load == "prefetch":
                prefetch_related_objects([root], lookup)
            target = getattr(root, lookup)
            assert target.parent_id is None
            assert redacted_fields(target) == frozenset({"parent"})
            assert target.actor() is None
            children = list(root.doc_set.all())
            assert children and all(child.actor() == OTHER for child in children)
            assert all(child.folder.parent_id is None for child in children)
    with actor_context(OTHER):
        bypassed = Doc.objects.sudo(reason="loaded bypass retained").get(pk=1)
        assert getattr(bypassed, lookup).parent_id == 3
        assert Doc.objects.with_actor(ACTOR).get(pk=1).folder.parent_id == 3


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("ENF.native-to-one-field-reads", "ENF.native-reader-write-separation")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
def test_relation_review_generic_peers_and_backing_cache(
    native_world, settings, mode, django_assert_num_queries
):
    settings.REBAC_FIELD_READ_MODE = mode
    rows = list(
        Doc.objects.with_actor(ACTOR).filter(pk__in=(1, 2)).order_by("pk").fetch_mode(FETCH_PEERS)
    )
    assert [row.generic_parent.parent_id for row in rows] == [3, None]
    assert all(row.generic_parent.actor() is None for row in rows)
    # A generic target can itself be an ungated intermediate of a later native hop.
    root = Doc.objects.with_actor(ACTOR).prefetch_related("generic_parent__folder").get(pk=12)
    assert root.generic_parent.folder.parent_id is None
    schema = native_schema("lazy-fk").replace(
        "definition spec/doc { permission read = authenticated }",
        "definition spec/doc { permission read = authenticated permission read__object_id = nil }",
    )
    install_schema(schema)
    root = (
        Doc.objects.with_actor(ACTOR)
        .prefetch_related("generic_parent", Prefetch("generic_parent", to_attr="generic_alias"))
        .get(pk=2)
    )
    with django_assert_num_queries(0):
        assert root.generic_parent is None and root.generic_alias is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("ENF.native-descriptors-intact")
@pytest.mark.parametrize("kind", ["forward", "reverse", "generic"])
def test_relation_review_replaced_descriptor_check(
    native_world, monkeypatch, kind, django_assert_num_queries
):
    with django_assert_num_queries(0):
        assert not [
            e
            for e in checks.run_checks(tags=[checks.Tags.models], databases=[])
            if e.id == "rebac.E033"
        ]
    if kind == "forward":
        model, name = Doc, "folder"
        replacement = ForwardManyToOneDescriptor(Doc._meta.get_field(name))
    elif kind == "reverse":
        model, name = Folder, "profile"
        replacement = ReverseOneToOneDescriptor(
            FolderProfile._meta.get_field("folder").remote_field
        )
    else:
        model, name = Doc, "generic_parent"
        replacement = GenericForeignKeyDescriptor(Doc._meta.get_field(name))
    monkeypatch.setattr(model, name, replacement)
    with django_assert_num_queries(0):
        errors = [
            e
            for e in checks.run_checks(tags=[checks.Tags.models], databases=[])
            if e.id == "rebac.E033"
        ]
    assert len(errors) == 1
    assert f"{model._meta.label}.{name}" in errors[0].msg
    assert errors[0].level == checks.ERROR
