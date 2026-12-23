"""Proposal 0030. A generic type selects existing target rows at every hop."""

import json
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db import connection, models, transaction
from django.db.models import Count, Exists, OuterRef
from django.test import override_settings

from rebac import (
    Consistency,
    ObjectRef,
    RelationshipTuple,
    SubjectRef,
    Zookie,
    backend,
    evaluator_scope,
    rowscope,
    share_id_sets,
    snapshot,
    system_context,
    write_relationships,
)
from rebac.compile import ctes, read
from rebac.evaluator import PermissionEvaluator
from spec.app.models import (
    CodedFolder,
    Doc,
    Folder,
    FolderProfile,
    GenericEdge,
    Key,
    TreeNode,
    TreeScope,
)
from spec.row_keys import DOC, OTHER, USER, capture, compare, rows, sweep
from spec.row_keys import compiled_candidates as compiled_candidates
from spec.scenarios.data import Row, Subject
from spec.scenarios.library import materialize
from spec.scenarios.review import edge, subject, world
from spec.security import security_world
from spec.surfaces.spicedb import SpiceDB
from spec.test_generic_backing import scenario

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.contract("KEYS.generic-target")]
FOLDER = "spec/folder"
FOLDER_ACTOR = SubjectRef.of(FOLDER, "1")
EDGE = "spec/genericedge"
OUTCOME = "lowered:unanchored"
IDS = tuple(map(str, range(1, 7)))


@pytest.mark.spicedb
@pytest.mark.contract(
    "KEYS.equal-rows", "SEM.gfk-relation", "SEM.gfk-multi-type", "SEM.gfk-target-gone"
)
@pytest.mark.parametrize("filtered", [False, True])
@pytest.mark.parametrize("expression", ["{arrow}", "(viewer + {arrow})", "(viewer & {arrow})"])
def test_generic_unanchored_cold_and_warm(oracle_channel, filtered, expression, settings):
    settings.REBAC_CONSTANT_ARM_REACH = settings.SPEC_MECHANISMS == "keys-reach"
    case = scenario(filtered=filtered, expression=expression)
    # Keep a different set of direct grants for the second reader.
    case = replace(case, facts=(*case.facts, edge("spec/doc:1#viewer@auth/user:2")))
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(case)
    with materialize(case), evaluator_scope():
        for action in ("per_type", "multi"):
            for actor in (USER, OTHER, USER, OTHER):
                held = {i for i in IDS if oracle.check(subject(str(actor)), action, DOC, i)}
                ids = set(map(int, held))
                with capture(False):
                    control = sweep(actor, action, ids=IDS)
                with capture() as (counts, _):
                    result = sweep(actor, action, ids=IDS)
                assert result == control == (Counter(ids), ids, len(ids), bool(ids), held, held)
                assert counts.dispatched == {
                    (DOC, action, "root", OUTCOME): 4,
                    (DOC, action, "candidates", OUTCOME): 2,
                }


POLICY = """
definition auth/user {}
definition spec/role { relation member: auth/user }
definition spec/folder {
    relation viewer: auth/user
    relation commenter: auth/user
    relation editor: auth/user
    relation manager: auth/user
    relation admin: spec/role // rebac:const=admin
    permission base = viewer
    permission comment = (commenter + base)
    permission write = editor
    permission manage = manager
    permission everyone = authenticated
    permission listed = authenticated
    permission elevated = admin->member
}
definition spec/doc {
    relation viewer: auth/user
    relation commenter: auth/user
    relation editor: auth/user
    relation manager: auth/user
    relation parent_doc: spec/doc // rebac:field=generic_parent
    relation shelf: spec/folder // rebac:field=generic_parent
    relation marked: spec/folder // rebac:field={"path":"generic_parent","filters":{"label__in":"12"}}
    relation tagged: spec/folder // rebac:field={"path":"generic_parent","filters":{"label":"doc-2"}}
    relation parent: spec/doc | spec/folder // rebac:field={"path":"generic_parent","generic":true}
    relation previous: spec/doc // rebac:field=parent
    relation link: spec/doc
    permission base = viewer
    permission comment = (commenter + base)
    permission write = editor
    permission manage = manager
    permission direct = shelf->base
    permission everyone = shelf->everyone
    permission elevated = shelf->elevated
    permission missing = parent->listed
    permission actor = shelf
    permission read = parent->base
    permission commented = (parent->comment + read)
    permission thread = ((commented + parent->write) + parent->manage)
    permission activity = ((viewer & shelf->comment) + direct)
    permission filtered = tagged->base
    permission different = (filtered + shelf->comment)
    permission scalar = marked->everyone
    permission two = parent_doc->read
    permission behind_key = previous->direct
    permission behind_wire = link->direct
    permission subtract = (viewer - read)
}
"""

CASE = world(
    POLICY,
    [
        edge("spec/folder:1#viewer@auth/user:1"),
        edge("spec/folder:99#viewer@auth/user:1"),
        edge("spec/folder:2#commenter@auth/user:1"),
        edge("spec/doc:1#viewer@auth/user:1"),
        edge("spec/doc:2#viewer@auth/user:1"),
        edge("spec/doc:6#link@spec/doc:2"),
        edge("spec/role:admin#member@auth/user:1"),
    ],
    [
        *scenario().rows,
        Row(FOLDER, "2"),
        Row(DOC, "7", parent="2", generic_parent=Subject(DOC, "2")),
        Row(DOC, "8", generic_parent=Subject(DOC, "99")),
        Row(DOC, "9", generic_parent=Subject(DOC, "4")),
        Row(DOC, "10", generic_parent=Subject(DOC, "5")),
        Row(DOC, "11", generic_parent=Subject(FOLDER, "2")),
    ],
)


@pytest.fixture
def pointers(settings):
    settings.REBAC_ACTOR_PROFILES = False
    with materialize(CASE):
        yield


def check(action, expected, *, model=Doc, using="default"):
    actor = FOLDER_ACTOR if action == "actor" else USER

    def run():
        return list(rows(actor, action, model).using(using))

    with capture(False, using) as (_, compiled):
        control = run()
    with capture("keys", using) as (counts, lowered):
        assert run() == control == expected
    assert counts.dispatched == {(model._meta.rebac_resource_type, action, "root", OUTCOME): 1}
    sql, binds = lowered[-1]
    reference, reference_binds = compiled[-1]
    assert len(sql.encode()) <= len(reference.encode()) and binds <= reference_binds, action
    return sql, json.loads(counts.json_lines())["arms"]


def selects(sql, model):
    return sql.count(f"FROM {connection.ops.quote_name(model._meta.db_table)}")


@pytest.mark.parametrize("action", ["direct", "everyone", "elevated", "missing"])
def test_generic_target_must_exist(pointers, action, settings):
    settings.REBAC_CONSTANT_ARM_REACH = settings.SPEC_MECHANISMS == "keys-reach"
    # 5 points to a granted but absent folder. Only the folder defines listed.
    sql, arms = check(action, [2] if action == "direct" else [2, 11])
    assert selects(sql, ContentType) == selects(sql, Folder) == 1
    assert sum(a["label"] == "kept:declared" for a in arms) == 1


TWO_POINTERS = """
definition auth/user {}
definition spec/doc { permission base = authenticated }
definition spec/folder { permission base = authenticated }
definition spec/genericedge {
    relation folder: spec/folder // rebac:field=target
    relation doc: spec/doc // rebac:field=other
    permission read = (folder->base + doc->base)
}
"""


def test_generic_undeclared_type_grants_nothing():
    with security_world(TWO_POINTERS):
        with system_context(reason="independent generic pointers"):
            doc = Doc.objects.create(pk=1)
            folder = Folder.objects.create(pk=1)
            actor = get_user_model().objects.create(pk=1, username="reader")
            GenericEdge.objects.create(pk=1, target=doc, other=folder)
            GenericEdge.objects.create(pk=2, target=actor)
            GenericEdge.objects.create(pk=3, target=folder)
            GenericEdge.objects.create(pk=4, other=doc)
        check("read", [3, 4], model=GenericEdge)


@pytest.mark.contract("ROUTE.one-alias-per-statement")
@pytest.mark.second_database
@pytest.mark.django_db(transaction=True, databases=["default", "second"])
def test_generic_type_lookup_on_the_statements_alias():
    with security_world(POLICY, using="second"):
        default = ContentType.objects.db_manager("default").get_for_model(Folder)
        types = ContentType.objects.db_manager("second")
        previous = types.get_for_model(Folder)
        if previous.pk == default.pk:
            types.filter(pk=previous.pk).update(model="reserved_folder")
            types.clear_cache()
        stored = types.get_for_model(Folder)
        assert stored.pk != default.pk
        # The default alias's folder id must name another type on this alias,
        # whatever earlier tests left in its content type table.
        types.get_or_create(
            pk=default.pk, defaults={"app_label": "spec_app", "model": f"unrelated_{default.pk}"}
        )
        with system_context(reason="separately numbered content types"):
            Folder.objects.create(pk=1)
            Doc.objects.create(pk=1, content_type_id=stored.pk, object_id=1)
            Doc.objects.create(pk=2, content_type_id=default.pk, object_id=1)
        sql, _ = check("everyone", [1], using="second")
        assert selects(sql, ContentType) == 1
        assert "app_label" in sql and "model" in sql
        with evaluator_scope(), capture(using="second") as (counts, _):
            assert list(rows(action="everyone").using("second")) == [1]
        assert probe_count(counts) == 1


@pytest.mark.contract("KEYS.equal-rows", "COST.exact-generic-pruning")
def test_generic_reference_type_choices(pointers):
    folder = ContentType.objects.get_for_model(Folder)
    doc = ContentType.objects.get_for_model(Doc)

    def held():
        return backend().held(subject=USER, action="read", resource_type=DOC, ids=["2"])

    for run, expected, origin in (
        (lambda: list(rows().filter(content_type_id=folder.pk)), [2], "root"),
        (held, {"2"}, "candidates"),
    ):
        for mode in (False, "keys"):
            with capture(mode) as (counts, sent):
                assert run() == expected
            sql, binds = sent[-1]
            assert selects(sql, ContentType) == selects(sql, Folder) == 1
            if not mode:
                size = len(sql.encode()), binds
            else:
                assert counts.dispatched == {(DOC, "read", origin, OUTCOME): 1}
                assert len(sql.encode()) <= size[0] and binds <= size[1]

    for mode in (False, "keys"):
        with system_context(reason="restore candidate"):
            Doc.objects.filter(pk=2).update(content_type=folder)
        moved = False

        def retarget(execute, sql, params, many, context):
            nonlocal moved
            if not moved and Doc._meta.db_table in sql and "object_id" in sql:
                moved = True
                with system_context(reason="retarget after candidate type selection"):
                    Doc.objects.filter(pk=2).update(content_type=doc)
            return execute(sql, params, many, context)

        with capture(mode), connection.execute_wrapper(retarget):
            # The new parent also grants. The original choice cannot admit it.
            assert held() == set()
        assert moved


@pytest.mark.contract("KEYS.structure")
def test_generic_one_guard_per_declared_type(pointers):
    sql, arms = check("thread", [2, 3, 7, 11])
    assert selects(sql, ContentType) == 2
    assert selects(sql, Folder) == 1
    # Outer query, scoped rows and the doc target.
    assert selects(sql, Doc) == 3
    assert [a["label"] for a in arms].count("kept:declared") == 2
    assert [a["label"] for a in arms].count("kept:unknown") == 8


@pytest.mark.contract("KEYS.equal-rows")
def test_generic_inside_an_intersection(pointers):
    # 11's folder has a commenter but 11 has no viewer.
    for action, expected in (("activity", [2]), ("different", [2, 11])):
        sql, _ = check(action, expected)
        assert selects(sql, ContentType) == 2


def test_generic_at_every_hop(pointers):
    sql, _ = check("two", [7])
    assert selects(sql, ContentType) == 3
    # The root names docs, but doc 2 names a folder at the next hop.
    doc = ContentType.objects.get_for_model(Doc)
    with capture() as (counts, sent):
        assert list(rows(action="two").filter(content_type_id=doc.pk)) == [7]
    assert counts.dispatched == {(DOC, "two", "root", OUTCOME): 1}
    assert selects(sent[-1][0], ContentType) == 3
    check("behind_key", [7])
    check("behind_wire", [6])


@pytest.mark.contract("KEYS.equal-rows")
def test_generic_names_the_actor(pointers):
    check("actor", [2])
    for actor in (USER, SubjectRef.of(FOLDER, "01"), SubjectRef.of(FOLDER, "99")):
        with capture(False):
            control = list(rows(actor, "actor"))
        with capture():
            assert list(rows(actor, "actor")) == control == []


@pytest.mark.contract("KEYS.grants-in-statement")
@pytest.mark.parametrize("change", ["move", "delete", "revoke"])
def test_generic_reads_its_facts_in_the_statement(pointers, change):
    with evaluator_scope(), override_settings(REBAC_ROW_SCOPE="keys"):
        prepared = rows(action="direct").scoped()
        assert list(prepared.all()) == [2]
        if change == "revoke":
            backend().delete_relationship(RelationshipTuple(ObjectRef(FOLDER, "1"), "viewer", USER))
        else:
            with system_context(reason="change the live generic edge"):
                if change == "move":
                    Doc.objects.filter(pk=2).update(object_id=2)
                else:
                    Folder.objects.filter(pk=1).delete()
        for mode in (False, "keys"):
            with capture(mode):
                assert list(prepared.all()) == []


@pytest.mark.contract("KEYS.embedded-reference", "KEYS.equal-rows")
def test_generic_embedded_contexts(pointers):
    def run():
        inner = rows()
        outer = Doc._base_manager.order_by("pk").values_list("pk", flat=True)
        match = Exists(inner.filter(pk=OuterRef("pk")))
        return (
            list(outer.exclude(pk__in=inner)),
            list(outer.filter(~match)),
            list(outer.annotate(total=Count("pk", filter=match)).filter(total=0)),
            list(outer.exclude(pk__in=inner[:1])),
            sorted(outer.order_by().difference(inner.order_by())),
        )

    with evaluator_scope():
        with capture(False) as (_, compiled):
            expected = run()
        with capture() as (counts, sent):
            assert run() == expected
        assert counts.dispatched == {(DOC, "read", "embedded", OUTCOME): 6}
        for (sql, binds), (reference, params) in zip(sent, compiled, strict=True):
            assert selects(sql, ContentType) == selects(reference, ContentType) >= 2
            assert len(sql.encode()) <= len(reference.encode()) and binds <= params


FORMS = {
    "direct": [2],
    "everyone": [2, 11],
    "elevated": [2, 11],
    "missing": [2, 11],
    "actor": [2],
    "read": [2, 3, 7],
    "thread": [2, 3, 7, 11],
    "activity": [2],
    "filtered": [2],
    "different": [2, 11],
    "scalar": [],
    "two": [7],
    "behind_key": [7],
    "behind_wire": [6],
}


@pytest.mark.contract("KEYS.structure")
@pytest.mark.parametrize("action", FORMS)
def test_generic_not_larger_than_compiled(pointers, action):
    check(action, FORMS[action])


@pytest.mark.contract("KEYS.fallback", "KEYS.structure")
@pytest.mark.parametrize(
    ("action", "selects", "depth"),
    [("actor", 2, 1), ("scalar", 2, 1), ("direct", 3, 2), ("two", 8, 3), ("behind_wire", 5, 4)],
)
def test_generic_binds_are_counted_as_emitted(pointers, monkeypatch, action, selects, depth):
    def run():
        return list(rows(FOLDER_ACTOR if action == "actor" else USER, action))

    with capture() as (_, sent):
        expected = run()
    binds = sent[-1][1]
    key = DOC, action
    limits = rowscope._KEY_LIMITS[connection.vendor]
    for limit, exact in (("selects", selects), ("depth", depth), ("binds", binds)):
        with monkeypatch.context() as patcher:
            patcher.setitem(
                rowscope._KEY_LIMITS, connection.vendor, limits._replace(**{limit: exact})
            )
            with capture() as (counts, _):
                assert run() == expected
            assert counts.dispatched == {(*key, "root", OUTCOME): 1}
            patcher.setitem(
                rowscope._KEY_LIMITS, connection.vendor, limits._replace(**{limit: exact - 1})
            )
            with patch.object(
                rowscope._Keys, "emit", side_effect=AssertionError("oversize emitted")
            ):
                assert compare("size", run, key=key) == expected


@pytest.mark.contract("KEYS.fallback", "ROUTE.one-alias-per-statement")
def test_generic_routing_and_exclusion(pointers):
    class OtherFolder:
        def db_for_read(self, model, **hints):
            return "elsewhere" if model is Folder else "default"

    with override_settings(DATABASE_ROUTERS=[OtherFolder()]):
        compare("alias")
    compare("exclusion", lambda: list(rows(action="subtract")), key=(DOC, "subtract"))


@pytest.mark.contract("KEYS.fallback", "COST.scope-set-once")
def test_generic_unused_lineage(settings):
    # Keep the empty reader's profile from proving the compiled root false.
    settings.REBAC_ACTOR_PROFILES = False
    with security_world("""
        definition auth/user {}
        definition tree/node {
            relation viewer: auth/user
            relation lineage: tree/node // rebac:lineage={"path":"path","parent":"parent","scope":["space","zone"],"width":6}
            permission read = lineage->viewer
        }
        definition spec/doc {
            relation link: tree/node // rebac:field=generic_parent
            permission read = link->read
        }
    """):
        # The field target can now keep the compiler's lineage. Embedded
        # reads retain it even when the generic source has no rows.
        with capture(False) as (_, control):
            assert list(rows().scoped()) == []
        with capture() as (counts, sent):
            assert list(rows().scoped()) == []
        assert not counts.facts
        if connection.vendor == "postgresql":
            # A compiled read materializes its scope set (COST.scope-set-once);
            # the lowering keeps its inline structure. Both share one fence.
            [(sql, _)], [(compiled, _)] = sent, control
            assert compiled.count(" AS MATERIALIZED (") == 1
            assert " AS MATERIALIZED (" not in sql
            fence = re.compile(r'"rebac_fence_\w+" AS \(')
            assert len(fence.findall(sql)) == len(fence.findall(compiled)) == 1
        else:
            assert sent == control
        assert counts.dispatched == {(DOC, "read", "embedded", OUTCOME): 1}
        assert json.loads(counts.json_lines())["arms"][0]["label"] == "kept:delegated"


@pytest.fixture
def generic_lineage(settings):
    # The intersection prevents both delegation and an inherited witness.
    # Reach alone can select the live admin arm instead of the lineage.
    settings.REBAC_CONSTANT_ARM_REACH = settings.REBAC_EVEN_EXCLUSION_FACTS = True
    with security_world("""
        definition auth/user {}
        definition spec/role { relation member: auth/user }
        definition tree/node {
            relation viewer: auth/user
            relation lineage: tree/node // rebac:lineage={"path":"path","parent":"parent","width":6}
            relation admin: spec/role // rebac:const=admin
            permission inherited = lineage->viewer
            permission read = (admin->member + inherited)
        }
        definition spec/doc {
            relation page: tree/node // rebac:field=generic_parent
            relation permit: auth/user
            relation alternate: auth/user
            permission linked = page->inherited
            permission read = (permit & page->read)
            permission profiled = (read + alternate)
        }
    """):
        admin = RelationshipTuple(ObjectRef("spec/role", "admin"), "member", USER)
        with system_context(reason="two links to one page and a document with no page"):
            page = TreeNode.objects.create(pk=1, path="/000001/")
            Doc.objects.create(pk=1, generic_parent=page)
            Doc.objects.create(pk=2, parent_id=1, generic_parent=page)
            Doc.objects.create(pk=3, parent_id=2)
            write_relationships(
                [
                    admin,
                    RelationshipTuple(ObjectRef("tree/node", "1"), "viewer", USER),
                    *(
                        RelationshipTuple(ObjectRef(DOC, str(pk)), "permit", USER)
                        for pk in (1, 2, 3)
                    ),
                ]
            )
        yield admin


@pytest.mark.contract(
    "KEYS.fallback", "KEYS.structure", "KEYS.pinned-choices", "COST.distinct-id-sets"
)
@pytest.mark.parametrize("reader", [USER, OTHER])
def test_repeated_embedded_fallback(settings, reader, generic_lineage):
    settings.REBAC_ACTOR_PROFILES = False
    for mode in (False, "keys"):
        with override_settings(REBAC_ROW_SCOPE=mode), evaluator_scope():
            # Register the lowered reader's lineage first. Reopening it
            # for a different reader forces the entire fallback local.
            linked = Doc.objects.with_actor(reader).with_action("linked").scoped()
            visible = Doc.objects.with_actor(USER).scoped()
            query = share_id_sets(Doc._base_manager.order_by("pk")).values_list(
                "pk",
                Exists(linked.filter(pk=OuterRef("pk"))),
                Exists(visible.filter(pk=OuterRef("pk"))),
                Exists(visible.filter(pk=OuterRef("parent_id"))),
                Exists(visible.filter(parent_id=OuterRef("pk"))),
            )
            with capture(mode) as (counts, sent):
                assert list(query) == [
                    (1, reader == USER, True, False, True),
                    (2, reader == USER, True, True, False),
                    (3, False, False, True, False),
                ]
            [(sql, binds)] = sent
            text, params = query.query.sql_with_params()
            assert (text, len(params)) == (sql, binds)
            # Only the fallback reads permit. One bind marks its one
            # definition, including when a nested WITH shadows a name.
            assert params.count("permit") == params.count("viewer") == 1
            if not mode:
                control = len(sql.encode()), binds
                continue
            assert counts.dispatched == {
                (DOC, "linked", "embedded", OUTCOME): 1,
                (DOC, "read", "embedded", "compiled:backing"): 3,
            }
            assert {"builds": 1, "hits": 3, "evictions": 0}.items() <= counts.statements.items()
            assert len(sql.encode()) <= control[0] and binds <= control[1]

            # The admin's covered page arm holds for this evaluator
            # (CONS.covered-read-scope); the next one rechecks the grant.
            # Its sibling holds for USER but was left out of this read.
            backend().delete_relationship(generic_lineage)
            assert [row[2:] for row in query.all()] == [
                (True, False, True),
                (True, True, False),
                (False, True, False),
            ]
            write_relationships([generic_lineage])
        backend().delete_relationship(generic_lineage)
        with evaluator_scope():
            assert all(not any(row[2:]) for row in query.all()), mode
        write_relationships([generic_lineage])


@pytest.mark.contract("KEYS.fallback", "KEYS.pinned-choices", "KEYS.structure")
def test_profiled_lineage_fallback(settings, generic_lineage, record_property):
    # The profile omits alternate. This reader also holds viewer, so only
    # the fixed-target answer can remove the lineage. Reproduce the former
    # omission by disabling reach for roots and candidates alone.
    for side, mode in (
        ("unprofiled", False),
        ("without_reach", "keys"),
        ("control", False),
        ("keys", "keys"),
        ("reuse", False),
    ):
        if side != "reuse":
            read.reset()
        with (
            evaluator_scope(),
            override_settings(
                REBAC_ACTOR_PROFILES=side != "unprofiled",
                REBAC_CONSTANT_ARM_REACH=side != "without_reach",
            ),
            capture(mode, parameters=True) as (counts, sent),
        ):
            assert list(rows(action="profiled")) == [1, 2]
            statements = {"root": sent[-1]}
            assert held_on(Doc, ["1", "2", "3"], "profiled") == {"1", "2"}
            statements["candidates"] = sent[-1]
            # Embedded reads already pinned the compiler's answers.
            with override_settings(REBAC_CONSTANT_ARM_REACH=True):
                inner = rows(action="profiled").scoped()
            assert list(inner.all()) == [1, 2]
            statements["embedded"] = sent[-1]
            query = Doc.objects.with_actor(USER).with_action("profiled").order_by("pk")
            assert list(
                query.values_list(
                    "pk",
                    Exists(inner.filter(pk=OuterRef("parent_id"))),
                    Exists(inner.filter(parent_id=OuterRef("pk"))),
                )
            ) == [(1, False, True), (2, True, False)]
            statements["combined"] = sent[-1]
        outcome = "compiled:backing" if mode else "compiled:mode"
        assert counts.dispatched == {
            (DOC, "profiled", "root", outcome): 2,
            (DOC, "profiled", "candidates", outcome): 1,
            (DOC, "profiled", "embedded", outcome): 3,
        }
        assert not counts.facts
        record_property(
            f"spec.lineage_{side}",
            {name: (len(sql.encode()), len(params)) for name, (sql, params) in statements.items()},
        )
        if side == "unprofiled":
            assert all("alternate" in params for _, params in statements.values())
            continue
        if side == "without_reach":
            unselected = statements
            continue
        if side == "control":
            control = statements
        if side == "reuse":
            assert counts.statements["builds"] == 0
        for name, (sql, params) in statements.items():
            assert "alternate" not in params and "viewer" not in params
            if name != "embedded":
                before, binds = unselected[name]
                assert "viewer" in binds and before != sql
            text, values = control[name]
            assert sql == text
            assert ctes._same_params(params, values)


@pytest.mark.contract("KEYS.fallback")
def test_generic_text_key(monkeypatch):
    # Both ends have compatible text columns in this model description.
    code = CodedFolder._meta.get_field("code")
    monkeypatch.setattr(code, "primary_key", True)
    monkeypatch.setattr(CodedFolder._meta, "pk", code)
    monkeypatch.setattr(Doc._meta.get_field("generic_parent"), "fk_field", "label")
    with security_world("""
        definition auth/user {}
        definition spec/codedfolder { permission read = authenticated }
        definition spec/doc {
            relation link: spec/codedfolder // rebac:field=generic_parent
            permission read = link->read
        }
    """):
        compare("backing")


PRESENT = pytest.mark.contract("KEYS.present-types", "KEYS.structure")
PARENTS = (Folder, Doc, CodedFolder, FolderProfile, TreeScope)
PARENT_WORLD = world(
    """
    definition auth/user {}
    definition spec/folder {
        relation viewer: auth/user
    }
    definition spec/codedfolder {
        relation viewer: auth/user
    }
    definition spec/folderprofile {
        relation viewer: auth/user
    }
    definition tree/scope {
        relation viewer: auth/user
    }
    definition spec/doc {
        relation viewer: auth/user
        relation shelf: spec/folder // rebac:field=generic_parent
        relation parent: spec/folder | spec/doc | spec/codedfolder | spec/folderprofile | tree/scope // rebac:field={"path":"generic_parent","generic":true}
        relation fixed: spec/doc // rebac:const=1
        relation fixed_here: spec/doc // rebac:const={"target_id":"1","filters":{"label":""}}
        relation previous: spec/doc // rebac:field=generic_parent
        permission narrow = shelf->viewer
        permission read = parent->viewer
        permission nested = previous->read
        permission constant_multi = fixed->read
        permission filtered_constant = fixed_here->read
        permission blocked = (read - viewer)
    }
    definition spec/genericedge {
        relation doc: spec/doc // rebac:field=target
        relation other_doc: spec/doc // rebac:field=other
        permission read = doc->read
        permission alternate = other_doc->read
    }
    """,
    [
        edge("spec/folder:1#viewer@auth/user:1"),
        edge("spec/folder:1#viewer@auth/user:2"),
        edge("spec/doc:1#viewer@auth/user:1"),
        edge("spec/codedfolder:1#viewer@auth/user:1"),
    ],
    projected=[
        edge("spec/doc:1#shelf@spec/folder:1"),
        edge("spec/doc:1#parent@spec/folder:1"),
        edge("spec/doc:3#parent@spec/doc:1"),
        edge("spec/doc:3#previous@spec/doc:1"),
        *(edge(f"spec/genericedge:{i}#doc@spec/doc:{i}") for i in (1, 2, 3)),
        *(edge(f"spec/genericedge:{i}#other_doc@spec/doc:{i}") for i in (1, 2, 3)),
        *(edge(f"spec/doc:{i}#fixed@spec/doc:1") for i in (1, 3, 4, 5)),
    ],
)


@pytest.fixture
def parents(settings):
    settings.REBAC_ACTOR_PROFILES = False
    settings.REBAC_CONSTANT_ARM_REACH = settings.SPEC_MECHANISMS == "keys-reach"
    with security_world(PARENT_WORLD.zed):
        with system_context(reason="present parent types"):
            folder = Folder.objects.create(pk=1)
            ignored = Key.objects.create(pk=1)
            third = CodedFolder.objects.create(pk=1)
            first = Doc.objects.create(pk=1, generic_parent=folder)
            Doc.objects.create(pk=3, generic_parent=first)
            Doc.objects.create(pk=4, object_id=1)
            Doc.objects.create(pk=5, generic_parent=ignored)
            doc = ContentType.objects.get_for_model(Doc)
            for i in (1, 2, 3):
                GenericEdge.objects.create(
                    pk=i, content_type=doc, object_id=i, other_content_type=doc, other_object_id=i
                )
        write_relationships(
            RelationshipTuple(
                ObjectRef(e.type, e.id), e.relation, SubjectRef.of(e.subject.type, e.subject.id)
            )
            for e in PARENT_WORLD.facts
        )
        yield ContentType.objects.get_for_model(third).pk


def parent_arms(counts):
    return [
        [a for a in event["arms"] if "[" in a["kind"]]
        for line in counts.json_lines().splitlines()
        if "arms" in (event := json.loads(line))
    ]


def probe_count(counts):
    return sum(n for (kind, _), n in counts.facts.items() if kind == "present-types")


@PRESENT
@pytest.mark.contract("KEYS.equal-rows", "SEM.gfk-multi-type")
@pytest.mark.spicedb
def test_present_types_prune_root_and_candidates(parents, oracle_channel):
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(PARENT_WORLD)
    with evaluator_scope():
        for model, ids in ((Doc, ("1", "3", "4", "5")), (GenericEdge, ("1", "2", "3"))):
            kind = model._meta.rebac_resource_type
            for actor in (USER, OTHER, USER, OTHER):
                held = {i for i in ids if oracle.check(subject(str(actor)), "read", kind, i)}
                expected = set(map(int, held))
                with capture(False) as (_, reference):
                    control = sweep(actor, "read", model=model, ids=ids)
                with capture() as (counts, actual):
                    result = sweep(actor, "read", model=model, ids=ids)
                assert (
                    result
                    == control
                    == (Counter(expected), expected, len(held), bool(held), held, held)
                )
                assert counts.dispatched == {
                    (kind, "read", "root", OUTCOME): 4,
                    (kind, "read", "candidates", OUTCOME): 2,
                }
                for arms in parent_arms(counts):
                    assert len(arms) == 2 + int(model is GenericEdge)
                    assert all(a["label"] == "needed" for a in arms)
                # The first root pays for the column. Compare the data
                # statements, including both candidate CASE projections.
                assert len(actual) == len(reference) + probe_count(counts)
                for (sql, binds), (original, params) in zip(
                    actual[probe_count(counts) :], reference, strict=True
                ):
                    assert len(sql.encode()) <= len(original.encode()) and binds <= params
                    if selects(sql, ContentType):
                        assert selects(sql, ContentType) == 2 + int(model is GenericEdge)
                        assert selects(sql, Folder) == 1
                        assert selects(sql, Doc) >= 2
                        assert all(selects(sql, target) == 0 for target in PARENTS[2:])


def unobserved_insert(type_id):
    # A consumer's plain QuerySet bypasses all owned managers and signals.
    models.QuerySet(model=Doc, using="default").bulk_create(
        [Doc(pk=2, content_type_id=type_id, object_id=1)]
    )


def held_on(model, ids, action="read"):
    return backend().held(
        subject=USER, resource_type=model._meta.rebac_resource_type, action=action, ids=ids
    )


@PRESENT
@pytest.mark.parametrize("separate", [False, True], ids=["historical", "postgres-read-committed"])
def test_first_insertion_between_probe_and_render(parents, separate):
    if separate and connection.vendor != "postgresql":
        pytest.skip("two connections under PostgreSQL READ COMMITTED")

    def insert():
        try:
            unobserved_insert(parents)
        finally:
            connection.close()

    with transaction.atomic(), evaluator_scope():
        with capture() as (cold, _):
            assert list(rows()) == [1, 3]
        assert probe_count(cold) == 1
        if separate:
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(insert).result()
        else:
            unobserved_insert(parents)
        with capture(False):
            assert list(rows()) == [1, 2, 3]
            assert rows().count() == 3 and list(rows()[1:2]) == [2]
            assert held_on(GenericEdge, ["2"]) == {"2"}
        with capture() as (warm, _):
            assert list(rows()) == [1, 3]
            assert rows().count() == 2 and list(rows()[1:2]) == [3]
            assert held_on(Doc, ["2"]) == {"2"}
            assert held_on(GenericEdge, ["2"]) == set()
            assert list(rows().filter(content_type_id=parents)) == [2]
        assert not warm.facts
    with evaluator_scope(), capture():
        assert list(rows()) == [1, 2, 3]
        assert held_on(GenericEdge, ["2"]) == {"2"}


@PRESENT
@pytest.mark.parametrize("reuse", [False, True])
@pytest.mark.parametrize("method", ["save", "update", "bulk_create", "delete"])
def test_owned_write_discards_the_observation(parents, settings, reuse, method):
    settings.REBAC_EVALUATOR_SCOPE_REUSE = reuse
    if method == "delete":
        unobserved_insert(parents)
    with evaluator_scope():
        with capture() as (cold, _):
            before = list(rows())
        assert probe_count(cold) == 1
        for rollback in (True, False):
            with transaction.atomic():
                with system_context(reason="owned generic write"):
                    if method == "save":
                        Doc(pk=2, content_type_id=parents, object_id=1).save()
                    elif method == "update":
                        Doc.objects.filter(pk=4).update(content_type_id=parents)
                    elif method == "bulk_create":
                        Doc.objects.bulk_create([Doc(pk=2, content_type_id=parents, object_id=1)])
                    else:
                        Doc.objects.filter(pk=2).delete()
                with capture() as (during, _):
                    changed = list(rows())
                assert not during.facts
                assert [a["label"] for a in parent_arms(during)[0]] == ["kept:declared"] * 5
                assert changed == {"delete": [1, 3], "update": [1, 3, 4]}.get(method, [1, 2, 3])
                transaction.set_rollback(rollback)
            with capture() as (after, _):
                assert list(rows()) == (before if rollback else changed)
            assert probe_count(after) == 1
            assert len(parent_arms(after)[0]) == 2 + int(rollback == (method == "delete"))


@PRESENT
@pytest.mark.contract("KEYS.embedded-reference")
def test_embedded_keeps_declared_types(parents):
    def run():
        inner = rows()
        outer = Doc._base_manager.order_by("pk").values_list("pk", flat=True)
        match = Exists(inner.filter(pk=OuterRef("pk")))
        return (
            list(outer.exclude(pk__in=inner)),
            list(outer.filter(~match)),
            list(outer.annotate(total=Count("pk", filter=match)).filter(total=0)),
            list(outer.exclude(pk__in=inner[1:2])),
            sorted(outer.order_by().difference(inner.order_by())),
        )

    with evaluator_scope():
        with capture():
            assert list(rows()) == [1, 3]
        unobserved_insert(parents)
        with capture(False):
            control = run()
        with capture() as (counts, _):
            assert run() == control == ([4, 5],) * 3 + ([1, 3, 4, 5], [4, 5])
        assert not counts.facts
        assert counts.dispatched == {(DOC, "read", "embedded", OUTCOME): 6}
        for arms in parent_arms(counts):
            assert [a["label"] for a in arms] == ["kept:declared"] * 5


@PRESENT
@pytest.mark.contract("KEYS.embedded-reference")
def test_snapshot_opened_after_an_observation(parents):
    with evaluator_scope(), capture() as (counts, _):
        assert list(rows()) == [1, 3]
        unobserved_insert(parents)
        for i in (1, 2):
            with snapshot.read_snapshot():
                assert snapshot.covers("default")
                with snapshot.read_snapshot():
                    assert list(rows()) == ([1, 2, 3] if snapshot.isolated("default") else [1, 3])
                assert probe_count(counts) == 1 + i * int(snapshot.isolated("default"))
                with capture() as (embedded, _):
                    assert list(rows().scoped()) == [1, 2, 3]
                assert not embedded.facts
                assert [a["label"] for a in parent_arms(embedded)[0]] == ["kept:declared"] * 5
                write_relationships(
                    [RelationshipTuple(ObjectRef(FOLDER, str(70 + i)), "viewer", USER)]
                )
                assert not snapshot.covers("default")
                with capture() as (broken, _):
                    assert list(rows().scoped()) == [1, 2, 3]
                assert not broken.facts and len(parent_arms(broken)[0]) == 5


@PRESENT
@pytest.mark.parametrize("reuse", [False, True])
def test_one_probe_per_column_per_unit(parents, settings, reuse):
    settings.REBAC_EVALUATOR_SCOPE_REUSE = reuse
    evaluator = PermissionEvaluator()
    for _ in range(2):
        with evaluator_scope(evaluator):
            with capture() as (candidate, sent):
                assert held_on(Doc, ["1", "3"]) == {"1", "3"}
                assert held_on(GenericEdge, ["1"], "read") == {"1"}
            # The second candidate column contains every declared type.
            # Both candidates use their own choices. Only the nested Doc
            # column is observed, once, inside the second query.
            assert len(sent) == 5 and probe_count(candidate) == 1
            # A candidate names a Doc at the root. The same physical
            # column below it must still admit the folder arm.
            with capture() as (nested, sent):
                assert held_on(Doc, ["3"], "nested") == {"3"}
            assert not nested.facts and len(sent) == 2
            assert len(parent_arms(nested)[0]) == 3
            evaluator.invalidate()
            with capture() as (counts, sent):
                assert list(rows(action="narrow")) == [1]
                assert list(rows(OTHER)) == [1]
                assert list(rows()) == [1, 3]
                with evaluator_scope(evaluator):
                    assert list(rows(model=GenericEdge)) == [1, 3]
                    assert list(rows(model=GenericEdge, action="alternate")) == [1, 3]
            assert len(sent) == 8 and list(counts.facts.values()) == [1, 1, 1]
            assert probe_count(counts) == 3
            assert len(parent_arms(counts)[2]) == 2
            with system_context(reason="unrelated field"):
                Doc.objects.filter(pk=1).update(label="renamed")
            with capture() as (warm, sent):
                assert list(rows()) == [1, 3]
            assert len(sent) == 1 and not warm.facts
    with capture() as (outside, _):
        assert list(rows()) == [1, 3]
    assert not outside.facts
    assert [a["label"] for a in parent_arms(outside)[0]] == ["kept:declared"] * 5


@PRESENT
@pytest.mark.contract("ROUTE.one-alias-per-statement", "KEYS.fallback")
def test_present_types_kept_hit_still_checks_routes(parents):
    class Router:
        moved = False

        def db_for_read(self, model, **hints):
            return "elsewhere" if self.moved and model is Folder else "default"

    router = Router()
    with (
        override_settings(DATABASE_ROUTERS=[router]),
        evaluator_scope(),
        capture() as (counts, sent),
    ):
        selection = (
            Doc._base_manager.filter(
                read.scope_expression(
                    backend=backend(),
                    model=Doc,
                    action="read",
                    actor=USER,
                    using="default",
                    origin="root",
                )
            )
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        assert list(selection.all()) == [1, 3]
        with patch.object(read.CompileProgram, "reachable", side_effect=AssertionError("rewalked")):
            assert list(selection.all()) == [1, 3]
        assert counts.statements["hits"] == 1
        router.moved = True
        assert list(selection.all()) == [1, 3]
    assert counts.dispatched == {
        (DOC, "read", "root", OUTCOME): 2,
        (DOC, "read", "root", "compiled:alias"): 1,
    }
    assert len(sent) == 4 and probe_count(counts) == 1


@PRESENT
@pytest.mark.contract("KEYS.fallback")
def test_present_types_change_no_eligibility(parents, monkeypatch):
    with evaluator_scope():
        with capture() as (blocked, sent):
            assert list(rows(action="blocked")) == [3]
        assert not blocked.facts and len(sent) == 1
        assert blocked.dispatched == {(DOC, "blocked", "root", "compiled:exclusion"): 1}
        limits = rowscope._KEY_LIMITS[connection.vendor]
        with monkeypatch.context() as patcher:
            patcher.setitem(rowscope._KEY_LIMITS, connection.vendor, limits._replace(selects=0))
            with capture() as (refused, sent):
                assert list(rows()) == [1, 3]
            assert not refused.facts and len(sent) == 1
            assert refused.dispatched == {(DOC, "read", "root", "compiled:size"): 1}
        monkeypatch.setitem(rowscope._KEY_LIMITS, connection.vendor, limits._replace(selects=6))
        with capture() as (root, _):
            assert list(rows()) == [1, 3]
        assert root.dispatched == {(DOC, "read", "root", OUTCOME): 1}
        with capture() as (embedded, sent):
            assert list(rows().scoped()) == [1, 3]
        assert not embedded.facts and len(sent) == 1
        assert embedded.dispatched == {(DOC, "read", "embedded", "compiled:size"): 1}


@PRESENT
@pytest.mark.parametrize("action", ["constant_multi", "filtered_constant"])
def test_present_types_stay_out_of_compiler_built_predicates(parents, action):
    with evaluator_scope():
        with capture():
            assert list(rows()) == [1, 3]
        unobserved_insert(parents)

        # Both compiler-built forms ask about the fixed row with every
        # declared target, even after the builder observed only two.
        def emit(expression):
            query = Doc._base_manager.filter(expression).order_by().values_list("pk", flat=True)
            with capture() as (counts, sent):
                assert sorted(query) == [1, 2, 3, 4, 5]
            assert not counts.facts
            return sent[-1]

        expressions = [
            read.scope_expression(
                backend=backend(),
                model=Doc,
                action=action,
                actor=USER,
                using="default",
                origin=origin,
            )
            for origin in ("root", "embedded")
        ]
        root, embedded = map(emit, expressions)
        assert root == embedded and selects(root[0], ContentType) == 5
        assert all(not expr.generic_types for expr in expressions)


@PRESENT
@pytest.mark.parametrize(
    "options", [{"consistency": Consistency.FULLY_CONSISTENT}, {"at_zookie": Zookie("local", "1")}]
)
def test_explicit_consistency_reaches_no_scope(parents, settings, options):
    settings.REBAC_CHECK_ROW_SCOPE = settings.REBAC_CONSTANT_ARM_REACH = True
    with (
        evaluator_scope(),
        capture() as (counts, _),
        patch.object(
            read,
            "_row_scope_yes",
            side_effect=AssertionError("explicit consistency reached a scope"),
        ),
    ):
        assert backend().has_access(
            subject=USER, resource=ObjectRef(DOC, "1"), action="read", **options
        )
    assert not counts.facts and not counts.dispatched


@PRESENT
@pytest.mark.parametrize("indexed", [True, False])
def test_present_types_probe_forms(parents, monkeypatch, indexed):
    column = Doc._meta.get_field("content_type")
    monkeypatch.setattr(column, "db_index", indexed)
    declared = tuple((model._meta.app_label, model._meta.model_name) for model in PARENTS)
    with capture() as (_, sent):
        answers = [
            read._parent_types("default", column, declared, indexed=form)
            for form in (True, False, None)
        ]
    assert answers == [declared[:2]] * 3
    assert len(sent) == 3 and sent[2] == sent[0 if indexed else 1]
    assert "EXISTS" in sent[0][0] and "DISTINCT" in sent[1][0]
    if not indexed:
        for fields, selected in ((["label", "content_type"], 1), (["-content_type", "label"], 0)):
            monkeypatch.setattr(Doc._meta, "indexes", [models.Index(fields=fields)])
            with capture() as (_, actual):
                assert read._parent_types("default", column, declared) == declared[:2]
            assert actual == [sent[selected]]
