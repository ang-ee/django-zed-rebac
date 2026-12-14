"""Proposal 0030. A generic type selects existing target rows at every hop."""

import json
from collections import Counter
from dataclasses import replace
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.db.models import Count, Exists, OuterRef
from django.test import override_settings

from rebac import (
    ObjectRef,
    RelationshipTuple,
    SubjectRef,
    backend,
    evaluator_scope,
    rowscope,
    system_context,
)
from spec.app.models import CodedFolder, Doc, Folder, GenericEdge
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
    assert sum(a["label"] == "needed" for a in arms) == 1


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
        with system_context(reason="separately numbered content types"):
            Folder.objects.create(pk=1)
            Doc.objects.create(pk=1, content_type_id=stored.pk, object_id=1)
            Doc.objects.create(pk=2, content_type_id=default.pk, object_id=1)
        sql, _ = check("everyone", [1], using="second")
        assert selects(sql, ContentType) == 1
        assert "app_label" in sql and "model" in sql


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
    assert [a["label"] for a in arms].count("needed") == 2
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
    for limit, exact in (("_SUBQUERIES", selects), ("_NESTING", depth), ("_BINDS", binds)):
        with monkeypatch.context() as patcher:
            patcher.setattr(rowscope, limit, exact)
            with capture() as (counts, _):
                assert run() == expected
            assert counts.dispatched == {(*key, "root", OUTCOME): 1}
            patcher.setattr(rowscope, limit, exact - 1)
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


@pytest.mark.contract("KEYS.fallback")
def test_generic_unused_lineage():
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
        compare("backing")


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
