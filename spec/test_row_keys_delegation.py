"""Delegation is planned at a field target's row, separately on each path."""

import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from sys import getsizeof
from unittest.mock import patch

import pytest
from django.contrib.contenttypes.models import ContentType
from django.db import connection, transaction
from django.db.models import Count, Exists, OuterRef
from django.test import override_settings
from django.utils import timezone

from rebac import (
    ObjectRef,
    RelationshipTuple,
    SubjectRef,
    backend,
    evaluator_scope,
    rowscope,
    system_context,
    testing,
    write_relationships,
)
from rebac.compile import ctes, read
from rebac.compile.predicate import Bound, Compiler
from rebac.compile.program import CompileProgram
from rebac.composition import ArmTag, TaggedComposition
from rebac.schema import parse_zed
from rebac.testing import install_schema
from spec.app.models import (
    Doc,
    FieldCollection,
    FieldLink,
    Folder,
    GenericEdge,
    TreeNode,
    TreeNullable,
)
from spec.row_keys import DOC, IDS, OTHER, USER, capture, compare, rows, sweep
from spec.row_keys import compiled_candidates as compiled_candidates
from spec.scenarios.data import Row
from spec.scenarios.library import materialize
from spec.scenarios.review import edge, subject, world
from spec.security import security_world
from spec.surfaces.spicedb import SpiceDB
from spec.test_row_keys_shapes import _profile_costs, compiler_for

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.contract("KEYS.fallback", "KEYS.delegated-target"),
]
FOLDER = "spec/folder"
PAGE = "tree/node"
SHELF = "tree/nullable"
EDGE = "spec/genericedge"
ACTIONS = ("read", "comment", "write", "manage")
EXCLUDED = """
definition auth/user {}
definition spec/folder {
    relation viewer: auth/user
    relation blocked: auth/user
    permission read = (viewer - blocked)
}
"""


def predict(model=Doc, action="read"):
    key = model._meta.rebac_resource_type, action
    plan = read._policy(backend()).row_plan(key)
    with override_settings(REBAC_ROW_SCOPE="keys"):
        explanation = rowscope.explain(model, USER, action)
    assert explanation["prediction"] and explanation["subqueries"] is None
    assert explanation["applies"] == (not plan.obstacles)
    assert explanation["blocked"] == list(plan.codes)
    assert explanation["obstacles"] == [
        {"key": "#".join(o.key), "code": o.code, **({"cause": o.cause} if o.cause else {})}
        for o in plan.obstacles
    ]
    assert explanation["delegations"] == [
        {
            "key": "#".join(d.key),
            "relation": d.relation,
            "target": "#".join(d.target),
            "obstacles": [
                {"key": "#".join(o.key), "code": o.code, **({"cause": o.cause} if o.cause else {})}
                for o in d.obstacles
            ],
        }
        for d in plan.delegations
    ]
    return plan


def test_plan_names_obstacles_and_delegation_points(settings):
    settings.REBAC_ACTOR_PROFILES = False
    text = EXCLUDED.replace(
        "permission read",
        """
        relation ownership: auth/user // rebac:attribute={"field":"id"}
        permission owned = ownership
        permission read""",
    )
    with security_world(
        text
        + """
        definition spec/doc {
            relation folder: spec/folder // rebac:field=folder
            relation viewer: auth/user
            relation audience: auth/user // rebac:attribute={"field":"id"}
            permission read = (folder->read + (viewer - audience))
            permission other = folder->read
            permission attribute = folder->owned
        }
    """
    ):
        plan = predict()
        assert [(o.key, o.code, o.cause) for o in plan.obstacles] == [
            ((DOC, "read"), "exclusion", ""),
            ((DOC, "audience"), "backing", "attribute"),
        ]
        (cut,) = plan.delegations
        assert (cut.key, cut.relation, cut.target) == ((DOC, "read"), "folder", (FOLDER, "read"))
        assert [(o.key, o.code) for o in cut.obstacles] == [((FOLDER, "read"), "exclusion")]
        assert not predict(action="other").obstacles
        (attribute,) = predict(action="attribute").delegations
        assert attribute.target == (FOLDER, "owned")
        assert [(o.key, o.cause) for o in attribute.obstacles] == [
            ((FOLDER, "ownership"), "attribute")
        ]
        with evaluator_scope(), capture() as (counts, _):
            for _ in range(2):
                assert list(rows()) == []
        events = list(map(json.loads, counts.json_lines().splitlines()))
        assert len(events) == 2 and not counts.facts
        for event in events:
            assert event["outcome"] == "compiled:exclusion"
            assert event["obstacles"] == ["exclusion", "backing"]


# Two generic pointers. One owner also reaches the other. Only the second
# owner names the second tree. The event has its own forward key.
SHAPES = """
definition auth/user {}
definition tree/node {
    relation viewer: auth/user
    relation lineage: tree/node // rebac:lineage={"path":"path","parent":"parent","width":6}
    relation hidden: tree/node // rebac:const={"target_id":"hidden","filters":{"name":"hidden"}}
    permission row_flag = authenticated
    permission manage = lineage->viewer
    permission write = (manage - hidden->row_flag)
    permission comment = (write - hidden->row_flag)
    permission read = (comment - hidden->row_flag)
}
definition tree/nullable {
    relation viewer: auth/user
    relation lineage: tree/nullable // rebac:lineage={"path":"path","parent":"parent","width":6}
    permission manage = lineage->viewer
    permission write = manage
    permission comment = write
    permission read = comment
}
definition spec/folder {
    relation previous: spec/folder // rebac:field=parent
    relation viewer: auth/user
    relation hidden: spec/folder // rebac:const={"target_id":"hidden","filters":{"id":1}}
    permission row_flag = authenticated
    permission manage = previous->viewer
    permission write = manage
    permission comment = (write - hidden->row_flag)
    permission read = (comment - hidden->row_flag)
}
definition spec/doc {
    relation hidden: spec/doc // rebac:const={"target_id":"hidden","filters":{"label":"hidden"}}
    relation page: tree/node // rebac:field=generic_parent
    relation event: spec/folder // rebac:field=generic_parent
    permission manage = (page->manage + event->manage)
    permission write = ((page->write + event->write) + manage)
    permission comment = ((page->comment + event->comment) + write)
    permission read = ((page->read + event->read) + comment)
    permission direct = authenticated
    permission filtered = (page->read - hidden->flag)
    permission flag = authenticated
}
definition spec/genericedge {
    relation page: tree/node // rebac:field=target
    relation event: spec/folder // rebac:field=target
    relation shelf: tree/nullable // rebac:field=target
    relation doc: spec/doc // rebac:field=target
    permission manage = (((page->manage + event->manage) + shelf->manage) + doc->manage)
    permission write = ((((page->write + event->write) + shelf->write) + doc->write) + manage)
    permission comment = ((((page->comment + event->comment) + shelf->comment) + doc->comment) + write)
    permission read = ((((page->read + event->read) + shelf->read) + doc->read) + comment)
}
"""


@pytest.mark.parametrize("flags", [True, False])
def test_composed_shapes_are_action_specific(flags, monkeypatch):
    if not flags:
        monkeypatch.setattr(rowscope, "_row_flag", lambda *args: False)
    with security_world(SHAPES):
        for index, action in enumerate(ACTIONS):
            for model in (Doc, GenericEdge):
                plan = predict(model, action)
                assert not plan.obstacles
                expected = Counter()
                for name in ACTIONS[index:]:
                    expected[PAGE, name] = 1 if model is Doc else 2
                    if model is GenericEdge:
                        expected[SHELF, name] = 1
                    if not flags and name in ("read", "comment"):
                        expected[FOLDER, name] = 1 if model is Doc else 2
                assert Counter(cut.target for cut in plan.delegations) == expected
                for cut in plan.delegations:
                    kind, target = cut.target
                    reasons = {"backing"} if kind in (PAGE, SHELF) else set()
                    if not flags and ((kind == PAGE and target != "manage") or kind == FOLDER):
                        reasons.add("exclusion")
                    assert {o.code for o in cut.obstacles} == reasons
                    assert all(o.cause == "lineage" for o in cut.obstacles if o.code == "backing")
        for model in (TreeNode, TreeNullable):
            assert "backing" in predict(model).codes
        direct = predict(Doc, "direct")
        assert not direct.delegations and not direct.obstacles


def test_exclusion_reached_both_ways_is_compiled():
    # The same alias is entered in a positive union and under an intersection.
    with security_world(
        EXCLUDED
        + """
        definition spec/doc {
            relation folder: spec/folder // rebac:field=folder
            relation viewer: auth/user
            permission alias = folder->read
            permission read = (alias + (viewer & alias))
        }
    """
    ):
        plan = predict()
        assert [c.target for c in plan.delegations] == [(FOLDER, "read")]
        assert [(o.key, o.code) for o in plan.obstacles] == [((FOLDER, "read"), "exclusion")]
        with evaluator_scope(), capture() as (counts, _):
            assert list(rows().scoped()) == []
        assert counts.dispatched == {(DOC, "read", "embedded", "compiled:exclusion"): 1}
        assert not counts.facts


@pytest.mark.parametrize(
    "expr",
    [
        "(viewer & folder->read)",
        "(folder->read & viewer)",
        "(viewer - folder->read)",
        "(viewer & (viewer - banned))",
        "(viewer - (viewer - banned))",
        "((viewer - banned) - banned)",
        "(filtered->read & viewer)",
    ],
)
def test_positions_that_do_not_delegate(expr):
    with security_world(
        EXCLUDED
        + """
        definition spec/doc {
            relation folder: spec/folder // rebac:field=folder
            relation filtered: spec/folder // rebac:field={"path":"folder","filters":{"label":"ok"}}
            relation viewer: auth/user
            relation banned: auth/user
            permission read = EXPR
            permission allowed = filtered->read
        }
    """.replace("EXPR", expr)
    ):
        plan = predict()
        assert not plan.delegations and plan.codes == ("exclusion",)
        # A source filter alone does not prohibit delegation (amended §5.2).
        allowed = predict(action="allowed")
        assert not allowed.obstacles and [c.relation for c in allowed.delegations] == ["filtered"]


@pytest.mark.parametrize("target", [False, True])
def test_tagged_site_blocks_delegation(target):
    schema = parse_zed(
        EXCLUDED
        + """
        definition spec/doc {
            relation folder: spec/folder // rebac:field=folder
            permission read = (authenticated + folder->read)
        }
    """
    )
    site = schema.get_permission(FOLDER if target else DOC, "read").expression
    tagged = TaggedComposition(schema, {}, {id(site): ArmTag(None, "test")})
    program = CompileProgram.build(schema, tagged=tagged)
    plan = rowscope._policy_plan(program, (DOC, "read"))
    assert not plan.delegations
    assert plan.codes == ("exclusion", "override")


@pytest.mark.spicedb
@pytest.mark.contract("KEYS.equal-rows")
@pytest.mark.parametrize("constant", [False, True])
def test_wire_identity_arrows_never_delegate(constant, oracle_channel, settings):
    settings.REBAC_CONSTANT_ARM_REACH = settings.SPEC_MECHANISMS == "keys-reach"
    link = edge("spec/doc:1#link@spec/folder:99")
    case = world(
        EXCLUDED
        + """
        definition spec/doc {
            relation link: spec/folder SUFFIX
            permission read = link->read
        }
        """.replace("SUFFIX", "// rebac:const=99" if constant else ""),
        [edge("spec/folder:99#viewer@auth/user:1"), *([] if constant else [link])],
        [Row(DOC, "1")],
        projected=[link] if constant else [],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(case)
    with materialize(case):
        assert not Folder._base_manager.exists()
        # The operation without an evaluator cannot select an own witness.
        assert compare("exclusion") == [1]
        # Plant a model-row lookup at this wire identity. The existing
        # grant has no row there, so this would lose the root.
        wrong = Folder._base_manager.filter(pk=99, pk__in=rows(model=Folder))
        assert list(Doc._base_manager.filter(Exists(wrong))) == []
        plan = predict()
        assert not plan.delegations and plan.codes == ("exclusion",)
        with evaluator_scope():
            for actor in (USER, OTHER, USER, OTHER):
                holds = oracle.check(subject(str(actor)), "read", DOC, "1")
                assert holds == (actor == USER)
                with capture(False):
                    control = sweep(actor, "read", ids=("1",))
                with capture() as (counts, _):
                    assert sweep(actor, "read", ids=("1",)) == control
                assert control == (
                    (Counter({1: 1}), {1}, 1, True, {"1"}, {"1"})
                    if holds
                    else (Counter(), set(), 0, False, set(), set())
                )
                assert not counts.facts
                for *_, outcome in counts.dispatched:
                    if outcome == "witness":
                        assert constant and holds
                    else:
                        assert outcome == "compiled:exclusion"


def test_recursive_component_is_one_boundary():
    with security_world("""
        definition auth/user {}
        definition spec/folder {
            relation parent: spec/folder // rebac:field=parent
            relation viewer: auth/user
            relation banned: auth/user
            permission item = (viewer - banned)
            permission read = (parent->item + parent->read)
            permission visit = (viewer + parent->visit)
        }
        definition spec/doc {
            relation folder: spec/folder // rebac:field=folder
            relation raw: spec/folder
            permission read = folder->read
            permission wire = raw->read
            permission visit = folder->visit
            permission stored = raw->visit
        }
    """):
        plan = predict()
        assert not plan.obstacles
        (cut,) = plan.delegations
        assert cut.target == (FOLDER, "read")
        assert {o.code for o in cut.obstacles} == {"recursion", "exclusion"}
        assert [c.target for c in predict(action="visit").delegations] == [(FOLDER, "visit")]
        for model, action in ((Folder, "visit"), (Doc, "stored")):
            refused = predict(model, action)
            assert not refused.delegations and refused.codes == ("recursion",)
        for model, action in ((Folder, "read"), (Doc, "wire")):
            refused = predict(model, action)
            assert not refused.delegations and refused.codes == ("exclusion", "recursion")


@pytest.mark.parametrize(
    ("declaration", "prefix", "obstacle"),
    [
        ("auth/user with flag", "caveat flag(on bool) { on }", "caveat"),
        ("auth/user with expiration", "use expiration", "expiry"),
        (
            "spec/group:one#member",
            "definition spec/group { relation member: auth/user }",
            "subject-shape",
        ),
    ],
)
def test_other_obstacles_in_a_target_stay_whole(declaration, prefix, obstacle):
    with security_world(
        prefix
        + "\n"
        + EXCLUDED.replace("viewer: auth/user", "viewer: " + declaration)
        + """
        definition spec/doc {
            relation folder: spec/folder // rebac:field=folder
            permission read = folder->read
        }
    """
    ):
        plan = predict()
        assert not plan.delegations and plan.codes == ("exclusion", obstacle)


@pytest.mark.parametrize(("path", "cause"), [("folder", "key"), ("missing", "unresolved")])
def test_unsupported_key_is_not_a_delegable_backing(path, cause):
    with security_world(
        """
        definition auth/user {}
        definition spec/folder { relation viewer: auth/user }
        definition spec/looseref {
            relation loose: spec/folder // rebac:field=PATH
            permission read = loose->viewer
        }
        definition spec/doc {
            relation ptr: spec/looseref // rebac:field=generic_parent
            permission read = ptr->read
        }
    """.replace("PATH", path)
    ):
        plan = predict()
        assert not plan.delegations and plan.codes == ("backing",)
        assert [(o.key, o.cause) for o in plan.obstacles] == [(("spec/looseref", "loose"), cause)]


def test_deepest_first():
    with security_world(SHAPES):
        plan = predict(GenericEdge, "manage")
        assert {c.target for c in plan.delegations} == {(PAGE, "manage"), (SHELF, "manage")}
        assert {c.key for c in plan.delegations} == {(DOC, "manage"), (EDGE, "manage")}
        # The left operand of a row flag stays positive.
        left = predict(Doc, "filtered")
        assert not left.obstacles and [c.target for c in left.delegations] == [(PAGE, "read")]


def test_unsupported_incoming_relation_cannot_cut_its_target():
    with security_world(
        EXCLUDED
        + """
        definition spec/doc {
            relation broken: spec/folder // rebac:field=no_such_field
            permission read = broken->read
        }
    """
    ):
        plan = predict()
        assert not plan.delegations
        assert plan.codes == ("exclusion", "backing")
        assert [(o.key, o.cause) for o in plan.obstacles] == [
            ((FOLDER, "read"), ""),
            ((DOC, "broken"), "unresolved"),
        ]


def test_unresolved_row_flag_reports_the_backing():
    program = CompileProgram.build(
        parse_zed("""
        definition auth/user {}
        definition spec/nomodel {
            relation viewer: auth/user
            relation hidden: spec/nomodel // rebac:const={"target_id":"hidden","filters":{"name":"hidden"}}
            permission row_flag = authenticated
            permission read = (viewer - hidden->row_flag)
        }
        """)
    )
    plan = rowscope._policy_plan(program, ("spec/nomodel", "read"))
    assert plan.reason == "backing" and not plan.delegations
    assert [(o.code, o.key, o.cause) for o in plan.obstacles] == [
        ("backing", ("spec/nomodel", "hidden"), "unresolved"),
    ]


def test_nested_field_target_and_fixed_predicate():
    with security_world(
        EXCLUDED
        + """
        definition spec/doc {
            relation folder: spec/folder // rebac:field=folder
            relation raw: spec/doc
            relation fixed: spec/doc // rebac:const=1
            permission item = folder->read
            permission read = raw->item
            permission constant = fixed->item
        }
    """
    ):
        # A stored link can reach a field on a source row. Only the field's
        # own model-row target is a boundary. A fixed predicate stays whole.
        plan = predict()
        (cut,) = plan.delegations
        assert not plan.obstacles
        assert (cut.key, cut.target) == ((DOC, "item"), (FOLDER, "read"))
        fixed = predict(action="constant")
        assert not fixed.delegations and fixed.codes == ("exclusion",)


STRUCTURE = pytest.mark.contract("KEYS.structure")
EQUAL = pytest.mark.contract("KEYS.equal-rows")
QUESTION = ("spec/role", "member", "admin")
ADMIN = RelationshipTuple(ObjectRef("spec/role", "admin"), "member", USER)
VIEWER = RelationshipTuple(ObjectRef(FOLDER, "1"), "viewer", USER)
LINKS = """
definition auth/user {}
definition spec/role {
    relation member: auth/user
}
definition spec/folder {
    relation viewer: auth/user
    relation blocked: auth/user
    relation hidden: auth/user
    relation editor: auth/user
    relation previous: spec/folder // rebac:field=parent
    relation admin: spec/role // rebac:const=admin
    permission read = (viewer - blocked)
    permission twice = (read - hidden)
    permission either = (viewer - (blocked + hidden))
    permission edit = (editor - blocked)
    permission recursive = (viewer + previous->recursive)
    permission admin_read = (admin->member + read)
    permission pinned = (admin_read - hidden)
    permission deeper = (previous->admin_read + (hidden - viewer))
    permission never = (nil - blocked)
}
definition spec/doc {
    relation viewer: auth/user
    relation editor: auth/user
    relation folder: spec/folder // rebac:field=folder
    relation filtered: spec/folder // rebac:field={"path":"folder","filters":{"label":"doc-1"}}
    relation parent_doc: spec/doc // rebac:field=parent
    relation ptr: spec/folder // rebac:field=generic_parent
    relation other: spec/doc // rebac:field=generic_parent
    relation raw: spec/doc
    relation admin: spec/role // rebac:const=admin
    permission read = folder->read
    permission again = folder->twice
    permission either = folder->either
    permission filtered_read = filtered->read
    permission recurse = folder->recursive
    permission generic = ptr->read
    permission several = (ptr->read + ptr->edit)
    permission mixed = (ptr->read + ptr->editor)
    permission different = (ptr->read + other->read)
    permission through_key = parent_doc->read
    permission through_wire = raw->read
    permission combined = ((viewer & editor) + read)
    permission shared = (read + generic)
    permission double = (read + folder->edit)
    permission repeated = (read + read)
    permission constant = folder->admin_read
    permission inside = folder->pinned
    permission deeper = folder->deeper
    permission both = (admin->member + inside)
    permission optional = (viewer + read)
    permission empty = folder->never
}
definition spec/fieldcollection {
    relation parents: spec/folder // rebac:field={"path":"fieldlink__folder","filters":{"fieldlink__data__mark":true}}
    permission read = parents->read
}
"""
LINKED = world(
    LINKS,
    [
        edge("spec/folder:1#viewer@auth/user:1"),
        edge("spec/folder:2#viewer@auth/user:2"),
        edge("spec/folder:2#editor@auth/user:1"),
        edge("spec/folder:3#viewer@auth/user:1"),
        edge("spec/folder:3#blocked@auth/user:1"),
        edge("spec/folder:2#hidden@auth/user:2"),
        edge("spec/doc:4#viewer@auth/user:1"),
        edge("spec/doc:4#editor@auth/user:1"),
        edge("spec/doc:4#raw@spec/doc:1"),
        edge("spec/doc:1#raw@spec/doc:2"),
    ],
    [
        Row(FOLDER, "1"),
        Row(FOLDER, "2", parent="1"),
        Row(FOLDER, "3"),
        Row(DOC, "1", folder="1", generic_parent=subject("spec/folder:1")),
        Row(DOC, "2", folder="2", parent="1", generic_parent=subject("spec/folder:2")),
        Row(DOC, "3", folder="3", parent="2", generic_parent=subject("spec/doc:1")),
        Row(DOC, "4", generic_parent=subject("spec/folder:99")),
    ],
    projected=[
        *(edge(f"spec/doc:{i}#folder@spec/folder:{i}") for i in "123"),
        *(edge(f"spec/doc:{i}#ptr@spec/folder:{i}") for i in "12"),
        edge("spec/folder:2#previous@spec/folder:1"),
        edge("spec/doc:1#filtered@spec/folder:1"),
        edge("spec/doc:2#parent_doc@spec/doc:1"),
        edge("spec/doc:3#parent_doc@spec/doc:2"),
        edge("spec/doc:3#other@spec/doc:1"),
        *(edge(f"spec/folder:{i}#admin@spec/role:admin") for i in "123"),
        *(edge(f"spec/doc:{i}#admin@spec/role:admin") for i in IDS),
    ],
)
GENERIC = ("generic", "several", "mixed", "different", "shared")
FORMS = (
    "read",
    "filtered_read",
    "recurse",
    "through_key",
    "through_wire",
    "combined",
    "double",
    "repeated",
    *GENERIC,
)


@pytest.fixture
def linked(settings):
    settings.REBAC_ACTOR_PROFILES = False
    settings.REBAC_CONSTANT_ARM_REACH = settings.SPEC_MECHANISMS == "keys-reach"
    with materialize(LINKED):
        yield


def events(counts):
    return [json.loads(line) for line in counts.json_lines().splitlines() if '"arms"' in line]


def delegated(counts):
    return [
        a["kind"]
        for event in events(counts)
        for a in event["arms"]
        if a["label"] == "kept:delegated"
    ]


def scope_binds(params):
    # Django compares the outer Boolean to True on SQLite. This bind
    # belongs to the scope but is outside its frozen id projection.
    return len(params) + int(not connection.features.has_native_boolean_field)


def smaller(actual, control):
    assert len(actual[0].encode()) <= len(control[0].encode())
    assert actual[1] <= control[1]


@EQUAL
@STRUCTURE
@pytest.mark.spicedb
def test_delegated_cold_and_warm(linked, oracle_channel):
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(LINKED)
    with evaluator_scope():
        for action in FORMS:
            for actor in (USER, OTHER, USER, OTHER):
                held = {i for i in IDS if oracle.check(subject(str(actor)), action, DOC, i)}
                ids = set(map(int, held))
                with capture(False):
                    control = sweep(actor, action, ids=IDS)
                with capture() as (counts, _):
                    observed = sweep(actor, action, ids=IDS)
                assert observed == control == (Counter(ids), ids, len(ids), bool(ids), held, held)
                outcome = "lowered:unanchored" if action in GENERIC else "lowered"
                assert counts.dispatched == {
                    (DOC, action, "root", outcome): 4,
                    (DOC, action, "candidates", outcome): 2,
                }, (action, counts.dispatched)
                assert delegated(counts)
                for event in events(counts):
                    kinds = [arm["kind"] for arm in event["arms"]]
                    assert len(set(kinds)) == len(kinds)
                    assert all(arm["label"] != "removable" for arm in event["arms"])


@EQUAL
@pytest.mark.contract("KEYS.embedded-reference")
def test_delegated_embedded_contexts(linked):
    def run():
        inner = rows(action="different")
        outer = Doc._base_manager.order_by("pk").values_list("pk", flat=True)
        held = Exists(inner.filter(pk=OuterRef("pk")))
        return (
            list(outer.exclude(pk__in=inner)),
            list(outer.filter(~held)),
            list(outer.annotate(n=Count("pk", filter=held)).filter(n=0)),
            list(outer.exclude(pk__in=inner[:1])),
            sorted(outer.order_by().difference(inner.order_by())),
        )

    with evaluator_scope():
        with capture(False):
            control = run()
        with capture() as (counts, _):
            assert run() == control == ([2, 4],) * 3 + ([2, 3, 4], [2, 4])
        assert not counts.facts
        assert len(delegated(counts)) == 12
        assert counts.dispatched == {(DOC, "different", "embedded", "lowered:unanchored"): 6}


@EQUAL
@pytest.mark.parametrize("even", [False, True])
@pytest.mark.parametrize("reach", [False, True])
def test_delegated_exclusion_polarity(linked, settings, even, reach):
    settings.REBAC_EVEN_EXCLUSION_FACTS = even
    settings.REBAC_CONSTANT_ARM_REACH = reach
    settings.REBAC_ACTOR_PROFILES = True
    with evaluator_scope():
        for action in ("read", "again", "either"):
            for actor in (USER, OTHER, USER, OTHER):
                with capture(False):
                    control = sweep(actor, action)
                with capture() as (counts, _):
                    assert sweep(actor, action) == control
                assert control[1] == ({1} if actor == USER else {2} if action == "read" else set())
                assert delegated(counts)


def prepared(action="read", actor=USER):
    expr = read.scope_expression(
        backend=backend(), model=Doc, action=action, actor=actor, using="default", origin="root"
    )
    return Doc._base_manager.filter(expr).order_by("pk").values_list("pk", flat=True)


@EQUAL
@pytest.mark.contract("KEYS.grants-in-statement")
@pytest.mark.parametrize("separate", [False, True], ids=["local", "postgres-read-committed"])
@pytest.mark.parametrize("change", ["revoke", "block", "move", "delete"])
def test_delegated_reads_its_facts_in_the_statement(linked, change, separate):
    if separate and connection.vendor != "postgresql":
        pytest.skip("two connections under PostgreSQL READ COMMITTED")

    def write():
        try:
            with system_context(reason="change after permission preparation"):
                if change == "revoke":
                    backend().delete_relationship(VIEWER)
                elif change == "block":
                    write_relationships(
                        [RelationshipTuple(ObjectRef(FOLDER, "1"), "blocked", USER)]
                    )
                elif change == "move":
                    Doc.objects.filter(pk=1).update(object_id=3)
                else:
                    Folder.objects.filter(pk=1).delete()
        finally:
            if separate:
                connection.close()

    with transaction.atomic(), evaluator_scope(), override_settings(REBAC_ROW_SCOPE="keys"):
        query = prepared("generic")
        assert list(query.all()) == [1]
        if separate:
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(write).result()
        else:
            write()
        with capture(False):
            assert list(query.all()) == []
        with capture() as (counts, _):
            assert list(query.all()) == []
        assert delegated(counts)


def statement(action="read", *, model=Doc, op=None, mode="keys", **kwargs):
    op = op or read._Operation.begin(backend(), USER, "default", use_profile=False)
    return read._scope_statement(
        op,
        model,
        (model._meta.rebac_resource_type, action),
        mode=mode,
        origin="root",
        reason="" if mode == "keys" else "mode",
        alias="default",
        **kwargs,
    )


@STRUCTURE
@pytest.mark.parametrize("vendor", ["native", "postgresql"])
def test_delegated_definitions_are_the_compilers(linked, vendor):
    op = read._Operation.begin(backend(), USER, "default", use_profile=False)
    with compiler_for(connection.vendor if vendor == "native" else vendor):
        for model, action in [*((Doc, action) for action in FORMS), (FieldCollection, "read")]:
            baseline, _, _ = statement(action, model=model, op=op, mode="", allow_keep=False)
            kept, reason, labels = statement(action, model=model, op=op, allow_keep=False)
            assert not reason and any(label == "kept:delegated" for _, label in labels), action
            smaller((kept.sql, len(kept.params)), (baseline.sql, len(baseline.params)))
            expected = {d.name: (d.sql, d.params) for d in baseline.definitions}
            assert len({d.name for d in kept.definitions}) == len(kept.definitions)
            for item in kept.definitions:
                assert (item.sql, item.params) == expected[item.name], action
            assert (
                kept.sql.count(
                    "FROM " + connection.ops.quote_name(read.SchemaGeneration._meta.db_table)
                )
                == 1
            )
            if action in ("read", "generic", "several", "repeated"):
                assert Folder._meta.db_table not in kept.body
            if action in ("mixed", "several"):
                assert kept.body.count("django_content_type") == 1


@STRUCTURE
@pytest.mark.parametrize("vendor", ["native", "postgresql"])
def test_shared_fixed_subject_set(vendor):
    policy = LINKS.replace(
        "definition spec/role {\n    relation member: auth/user",
        "definition spec/team { relation member: auth/user }\n"
        "definition spec/role {\n    relation member: auth/user | spec/team#member",
    )
    with security_world(policy):
        op = read._Operation.begin(backend(), USER, "default", use_profile=False)
        with compiler_for(connection.vendor if vendor == "native" else vendor):
            kept, reason, _ = statement("both", op=op, allow_keep=False)
            control = statement("both", op=op, mode="", allow_keep=False)[0]
            assert not reason
            smaller((kept.sql, len(kept.params)), (control.sql, len(control.params)))
            # The live fixed check outside the set must not expand the
            # team's membership again when the target already named it.
            (team,) = [
                d
                for d in kept.definitions
                if "spec/team" in d.params and "spec/role" not in d.params
            ]
            assert sum(d.sql.count(team.name) for d in kept.definitions) + kept.body.count(
                team.name
            ) == (1 if connection.vendor == "postgresql" else 2)
            sql, params = kept._alone(*kept._bind(kept.params), second=True)
            assert kept.row_size.placed >= scope_binds(params)
            assert kept.row_size.cursors >= len(ctes._FROM_ITEM.findall(sql))
            assert kept.row_size.nesting >= ctes._levels(sql, [])[0]


@EQUAL
@STRUCTURE
def test_delegated_path(linked):
    with system_context(reason="two independent join filters"):
        for pk in (1, 2):
            group = FieldCollection.objects.create(pk=pk)
            for target in (1, 2):
                FieldLink.objects.create(
                    collection=group, folder_id=target, data={"mark": pk == target}
                )
    with evaluator_scope():
        for actor in (USER, OTHER, USER, OTHER):
            with capture(False):
                control = sweep(actor, "read", model=FieldCollection, ids=("1", "2"))
            with capture() as (counts, _):
                assert sweep(actor, "read", model=FieldCollection, ids=("1", "2")) == control
            assert control[1] == ({1} if actor == USER else {2})
            assert len(delegated(counts)) == 6


@EQUAL
@STRUCTURE
def test_composed_dispatch(settings):
    settings.REBAC_ACTOR_PROFILES = False
    with security_world(SHAPES):
        with system_context(reason="tree rows"):
            page = TreeNode.objects.create(pk=1, path="/000001/")
            shelf = TreeNullable.objects.create(pk=2, path="/000002/")
            Doc.objects.create(pk=1, generic_parent=page)
            GenericEdge.objects.create(pk=1, target=page)
            GenericEdge.objects.create(pk=2, target=shelf)
            GenericEdge.objects.create(pk=3, target=Doc.objects.get(pk=1))
            write_relationships(
                [
                    RelationshipTuple(
                        ObjectRef(resource, "1" if resource == PAGE else "2"), "viewer", USER
                    )
                    for resource in (PAGE, SHELF)
                ]
            )

        with evaluator_scope():
            for model in (Doc, GenericEdge):
                for action in ACTIONS:
                    for actor in (USER, OTHER, USER, OTHER):
                        with capture(False):
                            control = sweep(actor, action, model=model, ids=IDS)
                        with capture() as (counts, _):
                            assert sweep(actor, action, model=model, ids=IDS) == control
                        assert control[1] == (
                            set() if actor == OTHER else {1} if model is Doc else {1, 2, 3}
                        )
                        assert delegated(counts) and all(
                            k[-1] == "lowered:unanchored" for k in counts.dispatched
                        )


@STRUCTURE
@pytest.mark.contract("COST.distinct-id-sets", "COST.caches-bounded")
def test_two_profile_page(settings, record_property):
    settings.REBAC_ACTOR_PROFILES = True
    settings.REBAC_ROW_SCOPE = "keys" if settings.SPEC_MECHANISMS.startswith("keys") else False
    controls = {}

    def page(actor):
        statements = []
        with evaluator_scope():
            for model in (Doc, GenericEdge, TreeNode, TreeNullable):
                resource = model._meta.rebac_resource_type
                for action in ACTIONS:
                    for origin, width in (
                        ("root", 0),
                        ("embedded", 0),
                        ("candidates", 1),
                        ("candidates", 16),
                        ("candidates", 256),
                    ):
                        query = testing._size_query(
                            model,
                            resource,
                            action,
                            actor,
                            "default",
                            origin,
                            list(range(1, width + 1)),
                            True,
                        )
                        statements.append(query.query.get_compiler(using="default").as_sql())
        if actor in controls:
            for (text, values), (sql, params) in zip(controls[actor], statements, strict=True):
                assert text == sql and ctes._same_params(values, params)
        else:
            controls[actor] = statements

    with security_world(SHAPES):
        with system_context(reason="generic arrows into two lineages"):
            node = TreeNode.objects.create(pk=1, path="/000001/")
            shelf = TreeNullable.objects.create(pk=2, path="/000002/")
            folder = Folder.objects.create(pk=1)
            doc = Doc.objects.create(pk=1, generic_parent=node)
            Doc.objects.create(pk=2, generic_parent=folder)
            for pk, target in enumerate((node, shelf, folder, doc), 1):
                GenericEdge.objects.create(pk=pk, target=target)
        write_relationships(
            [
                *(
                    RelationshipTuple(ObjectRef(PAGE, "1"), "viewer", actor)
                    for actor in (USER, OTHER)
                ),
                *(
                    RelationshipTuple(ObjectRef(SHELF, "2"), "viewer", actor)
                    for actor in (USER, OTHER)
                ),
                VIEWER,
            ]
        )
        costs = _profile_costs((USER, OTHER), page)
        off, on = costs["off"]["B"], costs["on"]["B"]
        assert on["definition_hits"] and off["builds"] == on["builds"]
        assert on["filters"] < off["filters"] and on["clones"] < off["clones"]
        record_property("spec.two_profiles", json.dumps(costs, sort_keys=True))


@EQUAL
@pytest.mark.contract("KEYS.grants-in-statement", "COST.distinct-id-sets")
def test_shared_target_binds_its_reader_and_clock(settings):
    settings.REBAC_ACTOR_PROFILES = True
    policy = "use expiration\n" + LINKS.replace(
        "relation viewer: auth/user", "relation viewer: auth/user with expiration", 1
    )
    with security_world(policy):
        with system_context(reason="one folder per document"):
            for pk in (1, 2):
                Folder.objects.create(pk=pk)
                Doc.objects.create(pk=pk, folder_id=pk)
        now = timezone.now()
        expires = now + timedelta(hours=1)
        write_relationships(
            [
                VIEWER,
                RelationshipTuple(ObjectRef(DOC, "1"), "editor", USER),
                RelationshipTuple(ObjectRef(FOLDER, "2"), "viewer", OTHER, expires_at=expires),
            ]
        )
        for mode in (False, "keys"):
            read.reset()
            with evaluator_scope(), capture(mode), patch.object(timezone, "now", return_value=now):
                assert list(rows()) == [1]
            with evaluator_scope(), capture(mode) as (counts, _):
                assert list(rows(OTHER)) == [2]
                assert counts.definitions["hits"] == 1
                with patch.object(timezone, "now", return_value=expires):
                    assert list(rows(OTHER)) == []


@EQUAL
@pytest.mark.contract("KEYS.pinned-choices", "KEYS.grants-in-statement")
@pytest.mark.parametrize(
    ("action", "choice", "inherited", "expected"),
    [
        ("inside", True, (), []),
        ("inside", False, (), [1]),
        ("constant", None, ((FOLDER, "admin_read"),), []),
        ("deeper", None, ((FOLDER, "admin_read"),), []),
    ],
)
def test_pins_inside_a_delegated_target(linked, action, choice, inherited, expected):
    if choice is not False:
        write_relationships([ADMIN])
    with evaluator_scope():
        expr = read.scope_expression(
            backend=backend(), model=Doc, action=action, actor=USER, using="default", origin="root"
        )
        # Exercise each pinned state independently of witness discovery order,
        # beneath any covering witness (CONS.covered-read-scope).
        expr.covering = None
        expr.inherited = inherited
        expr.answers = {} if choice is None else {QUESTION: choice}
        query = Doc._base_manager.filter(expr).order_by("pk").values_list("pk", flat=True)
        if choice is not False:
            backend().delete_relationship(ADMIN)
        with capture(False) as (_, reference):
            control = list(query.all())
        with capture() as (counts, sent):
            assert list(query.all()) == control == expected
        assert bool(delegated(counts)) == (action != "constant")
        assert counts.dispatched == {(DOC, action, "root", "lowered"): 1}
        smaller(sent[-1], reference[-1])
        if action == "deeper":
            kept, _, _ = statement(action, inherited=inherited)
            assert Folder._meta.db_table in kept.body


@EQUAL
@pytest.mark.contract("KEYS.generic-target")
def test_reference_type_choices_before_delegation(linked):
    folder = ContentType.objects.get_for_model(Folder)
    doc = ContentType.objects.get_for_model(Doc)
    for mode in (False, "keys"):
        with capture(mode) as (counts, _):
            assert list(rows(action="different").filter(content_type=folder)) == [1]
            assert backend().held(
                subject=USER, resource_type=DOC, action="different", ids=("1",)
            ) == {"1"}
        if mode:
            assert len(delegated(counts)) == 2
            assert all("ptr" in kind for kind in delegated(counts))
    original = read._row_verdicts

    def moved(*args, **kwargs):
        assert kwargs["generic_types"]
        with system_context(reason="parent changes after candidate observation"):
            Doc.objects.filter(pk=1).update(content_type=doc)
        return original(*args, **kwargs)

    for mode in (False, "keys"):
        with system_context(reason="restore candidate"):
            Doc.objects.filter(pk=1).update(content_type=folder)
        with capture(mode), patch.object(read, "_row_verdicts", moved):
            assert (
                backend().held(subject=USER, resource_type=DOC, action="different", ids=("1",))
                == set()
            )
        assert 1 in rows(action="different")


@STRUCTURE
@pytest.mark.contract("KEYS.grants-in-statement")
def test_one_gate(linked):
    kept, _, _ = statement("shared")
    table = read.SchemaGeneration._meta.db_table
    assert kept.sql.count("FROM " + connection.ops.quote_name(table)) == 1
    assert all(table not in d.sql for d in kept.definitions if not d.independent)
    query = prepared("shared")
    with capture():
        assert list(query.all()) == [1]
    backend().set_schema(
        parse_zed(
            LINKS.replace("permission read = folder->read", "permission read = authenticated")
        )
    )
    for mode in (False, "keys"):
        with capture(mode):
            assert list(query.all()) == []


@STRUCTURE
def test_asked_once_at_emit(linked, monkeypatch):
    calls = []
    emit = rowscope._Keys.emit
    target = Compiler._target_ids
    serving = []

    def ask(compiler, type_, name, model, identity, bound, visits, depth_possible):
        if (type_, name) == (FOLDER, "read"):
            assert bound is Bound.LOWER and depth_possible
            assert (
                not compiler._negated
                and not compiler._converging
                and not compiler._wildcard_constraint
            )
            assert visits[(DOC, "shared")] == 1
            assert visits["#hops", ""] == 1 and not compiler._path((type_, name), visits)
            calls.append(compiler)
        return target(compiler, type_, name, model, identity, bound, visits, depth_possible)

    def record(plan):
        assert plan.compiler not in calls and not plan.compiler._id_sets
        serving.append(plan.compiler)
        return emit(plan)

    monkeypatch.setattr(Compiler, "_target_ids", ask)
    monkeypatch.setattr(rowscope._Keys, "emit", record)
    kept, _, _ = statement("shared")
    assert statement("shared")[0] is kept
    assert (
        len(calls) == 2
        and len(serving) == 1
        and calls[0] is not serving[0]
        and calls[1] is serving[0]
    )
    assert len(kept.row_labels) == 2
    monkeypatch.setattr(Compiler, "_target_ids", target)
    assert statement("empty")[0] is False and not serving[-1]._id_sets
    install_schema(
        LINKS.replace(
            "permission empty =",
            "permission dropped = (read + authenticated)\n    permission empty =",
        )
    )
    every, _, _ = statement("dropped")
    assert every.every and not serving[-1]._id_sets


@STRUCTURE
def test_memo_and_state_are_as_found(linked, monkeypatch):
    compilers = []
    original = Compiler.holds

    def hold(compiler, key, at, *args, **kwargs):
        if key == (DOC, "both"):
            compilers.append(compiler)
        return original(compiler, key, at, *args, **kwargs)

    monkeypatch.setattr(Compiler, "holds", hold)
    original_emit = rowscope._Keys.emit

    def emit(keys):
        compilers.append(keys.compiler)
        return original_emit(keys)

    monkeypatch.setattr(rowscope._Keys, "emit", emit)
    for mode in ("", "keys"):
        statement("both", mode=mode, even_exclusion_facts=True, answers={QUESTION: None})
    compiled, serving = compilers
    assert serving._folded == compiled._folded and serving.answers == compiled.answers
    assert serving.even_exclusion_facts and not serving._negated and not serving._converging
    assert serving._wildcard_constraint == compiled._wildcard_constraint
    target = (FOLDER, "pinned")
    reach = serving.program.reachable(target)
    assert {k for k in serving._memo if k[0] in reach and not k[-2]} == {
        k for k in compiled._memo if k[0] in reach
    }
    assert {k[-2] for k in serving._memo if k[0] == QUESTION[:2]} == {False, True}


@EQUAL
@pytest.mark.contract("KEYS.pinned-choices", "KEYS.exact-kinds")
def test_wrong_configuration_is_caught(linked):
    def result():
        expr = read.scope_expression(
            backend=backend(),
            model=Doc,
            action="inside",
            actor=USER,
            using="default",
            origin="root",
        )
        expr.answers = {QUESTION: True}
        return set(Doc._base_manager.filter(expr).values_list("pk", flat=True))

    with capture(False):
        expected = result()
    original = Compiler._target_ids

    def forget(compiler, *args):
        compiler.answers = {}
        return original(compiler, *args)

    with capture():
        assert result() == expected == set()
        read.reset()
        with patch.object(Compiler, "_target_ids", forget):
            assert result() == {1}

    def wrong_profile(compiler, *args):
        compiler.profile = frozenset()
        return original(compiler, *args)

    with capture(False):
        expected = set(rows())
    with capture(), patch.object(Compiler, "_target_ids", wrong_profile):
        assert expected == {1} and set(rows()) == set()


@STRUCTURE
@pytest.mark.contract("KEYS.exact-kinds")
def test_reader_past_the_bound(linked, settings, monkeypatch):
    settings.REBAC_ACTOR_PROFILES = True
    monkeypatch.setattr(read, "_PROFILE_ROWS", 1)
    with evaluator_scope():
        with capture(False):
            expected = sweep(USER, "optional", ids=IDS)
        with (
            capture() as (counts, _),
            patch.object(read, "_profile_probes", wraps=read._profile_probes) as probes,
        ):
            assert sweep(USER, "optional", ids=IDS) == expected
        assert expected[1] == {1, 4}
        assert all(
            pair == (DOC, "viewer") for call in probes.call_args_list for pair in call.args[2]
        )
        assert delegated(counts)

    # Hold every shape input fixed except names in/out of the target.
    def build(profile):
        op = read._Operation.begin(backend(), USER, "default", use_profile=False)
        grants = read._Profile(frozenset((read.PROFILE_ANY, name) for name in profile))
        return statement(op=replace(op, grants=grants))[0]

    with capture() as (counts, _):
        first = build(("viewer", "blocked"))
        second = build(("viewer", "editor"))
        assert first is not second
        assert build(("viewer", "editor", "unused")) is second
    assert {"builds": 2, "hits": 1, "evictions": 0}.items() <= counts.statements.items()


@pytest.mark.contract("COST.caches-bounded")
def test_target_key_and_shared_budget(linked, settings):
    settings.REBAC_ACTOR_PROFILES = True
    with evaluator_scope():
        op = read._Operation.begin(backend(), USER, "default")
    read.reset()
    key = FOLDER, "read"

    def project(*, profile=op.profile, visits=None, bound=Bound.LOWER, **pins):
        compiler = op.compiler(op.verdicts(key), **pins)
        compiler.profile = profile
        return compiler._target_ids(*key, Folder, "pk", bound, visits or {}, True)

    with testing.count_scopes() as counts:
        project()
        assert counts.definitions == {"builds": 1, "hits": 0}
        assert counts.statements["entries"] == 1
        budget = counts.statements["bytes"]
        # Unrelated choices and visit markers disappear. A broad name in
        # reach, even one made redundant by a concrete grant, must not.
        project(profile=op.profile | {(DOC, "unused")}, visits={(DOC, "read"): 1})
        project(answers={QUESTION: False}, witnessed=frozenset({(DOC, "read")}))
        assert counts.definitions["hits"] == 2
        project(profile=op.profile | {(read.PROFILE_ANY, "viewer")})
        project(bound=Bound.UPPER)
        project(visits={key: 1, ("#seen", "spec/folder#read"): 0, ("#hops", ""): 1})
        assert counts.definitions["builds"] == 4
        assert counts.statements["entries"] == 4
        # Refresh the original, then evict even that definition with a
        # whole statement under the same budget.
        project()
        with override_settings(REBAC_KEPT_STATEMENT_BYTES=budget):
            op._remember(("constant",), False)
            assert counts.statements["entries"] == 1 and counts.statements["evictions"] == 4
            project()
            assert counts.statements["entries"] == 1 and counts.statements["bytes"] == budget
            assert counts.statements["evictions"] == 5
        read.reset()
        assert counts.statements["bytes"] == counts.statements["entries"] == 0
        with override_settings(REBAC_KEPT_STATEMENT_BYTES=1):
            project()
            assert counts.statements["oversized"] == 1 and counts.statements["entries"] == 0

    # A reachable pinned answer or fold distinguishes otherwise identical
    # targets. A positive inherited witness expands the projection instead.
    key = FOLDER, "admin_read"
    role = op.profile | {QUESTION[:2]}
    with testing.count_scopes() as choices:
        project(profile=role)
        project(profile=role, answers={QUESTION: False})
        project(profile=role, answers={QUESTION: True})
        project(profile=role, fold=key)
        project(profile=role, witnessed=frozenset({key}))
        assert choices.definitions == {"builds": 4, "hits": 0, "refused:expanded": 1}


@STRUCTURE
def test_shared_target_refusals(settings, record_property):
    settings.REBAC_ACTOR_PROFILES = True
    schema = "caveat flag(on bool) { on }\n" + LINKS.replace(
        "relation hidden: auth/user",
        "relation hidden: auth/user with flag\n    relation members: auth/user | spec/folder#members",
    )
    with security_world(schema), evaluator_scope(), testing.count_scopes() as counts:
        write_relationships([VIEWER])
        op = read._Operation.begin(backend(), USER, "default")
        key = FOLDER, "read"
        verdicts = op.verdicts(key)

        def project(compiler, name="read"):
            compiler._target_ids(FOLDER, name, Folder, "pk", Bound.LOWER, {}, True)

        first = op.compiler(verdicts)
        project(first)
        assert counts.definitions["builds"] == 1
        # A collision on the final name must leave no earlier registration
        # behind. Compare against a fresh build with the same occupied name.
        before = list(first._id_sets.values())
        assert len(before) > 1
        op.tables.add(before[-1].name)
        collision = op.compiler(verdicts)
        project(collision)
        with patch.object(read._Operation, "_definitions", lambda *_: ((), (), "")):
            ordinary = op.compiler(verdicts)
            project(ordinary)
        assert list(collision._id_sets.values()) == list(ordinary._id_sets.values()) != before
        op.tables.remove(before[-1].name)
        project(op.compiler(op.verdicts((FOLDER, "twice"))), "twice")
        project(op.compiler(replace(verdicts, true_keys=frozenset({"key"}))))
        project(replace(op, context={}).compiler(verdicts))
        project(replace(op, constraint=True).compiler(verdicts))
        project(op.compiler(verdicts, parametric=False))
        actor = SubjectRef.of(FOLDER, "1", "viewer")
        project(read._Operation.begin(backend(), actor, "default").compiler(verdicts))
        project(replace(op, grants=None).compiler(verdicts))
        project(op.compiler(verdicts), "members")
        project(op.compiler(verdicts), "never")
        project(op.compiler(verdicts, witnessed=frozenset({key})))
        inline = op.compiler(verdicts)
        inline._inline_target = True
        project(inline)
        sizing = op.compiler(verdicts)
        sizing._sizing = True
        project(sizing)
        fixed = op.compiler(verdicts)
        fixed._fixed_probes = frozenset({(FOLDER, "viewer")})
        project(fixed)
        assert counts.definitions == {
            "hits": 0,
            "builds": 1,
            "refused:name": 1,
            "refused:caveat": 1,
            "refused:verdicts": 1,
            "refused:context": 1,
            "refused:wildcard-constraint": 1,
            "refused:binding": 1,
            "refused:subject-set": 1,
            "refused:unprofiled": 1,
            "refused:set-closure": 1,
            "refused:no-definition": 1,
            "refused:expanded": 1,
            "refused:inline-target": 1,
            "refused:sizing": 1,
            "refused:fixed-memo": 1,
        }
        assert counts.statements["entries"] == 1
        record_property("spec.target_refusals", json.dumps(dict(counts.definitions)))


@pytest.mark.contract("COST.caches-bounded")
def test_kept_bytes_include_definitions_parameters_and_description(linked):
    with capture() as (counts, _):
        template = statement("shared")[0]
        assert template.definitions and template.params and template.description
        size = counts.statements["bytes"]
        assert counts.statements["entries"] == 1
        with patch.object(read, "getsizeof", side_effect=AssertionError("remeasured a hit")):
            assert statement("shared")[0] is template
    assert counts.statements["bytes"] == size
    assert size >= (
        getsizeof(template.body)
        + getsizeof(template.params)
        + sum({id(value): getsizeof(value) for value in template.params}.values())
        + getsizeof(template.description)
        + sum(
            getsizeof(item.sql) + getsizeof(item.params) + getsizeof(item.template)
            for item in template.definitions
        )
    )


@STRUCTURE
def test_delegated_reference_counts_one(linked, monkeypatch):
    limits = rowscope._KEY_LIMITS[connection.vendor]
    monkeypatch.setitem(rowscope._KEY_LIMITS, connection.vendor, limits._replace(selects=1))
    kept, reason, _ = statement("read")
    assert not reason and kept.row_size.selects == kept.row_size.depth == 1
    assert kept.row_size.named == scope_binds(kept.params)
    with patch.object(rowscope._Keys, "emit", side_effect=AssertionError("oversize emitted")):
        assert statement("optional")[1] == "size"
        monkeypatch.setitem(rowscope._KEY_LIMITS, connection.vendor, limits._replace(selects=0))
        assert statement("read")[1] == "size"


@STRUCTURE
@pytest.mark.parametrize("quantity", ["named", "placed", "cursors", "nesting"])
def test_physical_bound_at_each_quantity(linked, monkeypatch, quantity):
    monkeypatch.setattr(ctes, "counts_cte_copies", lambda _: True)
    kept = statement("shared", allow_keep=False)[0]
    cost = getattr(kept.row_size, quantity)
    limits = rowscope._Keys.limits("default")
    assert cost > 0
    with patch.object(ctes, "_placed", side_effect=AssertionError("expanded during measurement")):
        for extra in (0, -1):
            monkeypatch.setattr(
                rowscope._Keys,
                "limits",
                staticmethod(
                    lambda using, extra=extra: limits._replace(**{quantity: cost + extra})
                ),
            )
            if not extra:
                assert statement("shared", allow_keep=False)[1] == ""
            else:
                with patch.object(
                    rowscope._Keys, "emit", side_effect=AssertionError("oversize emitted")
                ):
                    assert statement("shared", allow_keep=False)[1] == "size"


@STRUCTURE
def test_binary_diamond_behind_one_reference(linked, monkeypatch):
    # Real Django projections with one 64-slot leaf, then nine doublings.
    def diamond(compiler, *args):
        source = Folder._base_manager.all()
        ids = compiler._ids(source.filter(pk__in=range(64)).values("pk"))
        for _ in range(9):
            member = source.filter(pk__in=ids).order_by().values("pk")
            ids = compiler._ids(member.union(member, all=True))
        return ids

    monkeypatch.setattr(Compiler, "_target_ids", diamond)
    monkeypatch.setattr(ctes, "counts_cte_copies", lambda _: False)
    kept = statement(allow_keep=False)[0]
    assert kept.row_size.selects == 1 and kept.row_size.named == scope_binds(kept.params)
    monkeypatch.setattr(ctes, "counts_cte_copies", lambda _: True)
    with (
        patch.object(rowscope._Keys, "emit", side_effect=AssertionError("oversize emitted")),
        patch.object(ctes, "_placed", side_effect=AssertionError("expanded text")),
    ):
        assert statement(allow_keep=False)[1] == "size"
        monkeypatch.setattr(type(connection.features), "max_query_params", None)
        limits = rowscope._KEY_LIMITS[connection.vendor]
        monkeypatch.setitem(rowscope._KEY_LIMITS, connection.vendor, limits._replace(binds=65535))
    sized = statement(allow_keep=False)[0].row_size
    assert sized.placed == sized.binds + 32768


@STRUCTURE
@pytest.mark.parametrize("slots", [1, 16, 256])
def test_delegated_forms_are_counted_as_emitted(linked, slots, monkeypatch):
    monkeypatch.setattr(ctes, "counts_cte_copies", lambda _: True)
    kept = statement(model=FieldCollection, slots=slots)[0]
    size = kept.row_size
    assert size.named == scope_binds(kept.params) and size.named >= slots + 6
    sql, params = kept._alone(*kept._bind(kept.params), second=True)
    assert size.placed == scope_binds(params)
    assert size.cursors >= len(ctes._FROM_ITEM.findall(sql))
    assert size.nesting >= ctes._levels(sql, [])[0]
    limits = rowscope._KEY_LIMITS[connection.vendor]
    monkeypatch.setitem(
        rowscope._KEY_LIMITS, connection.vendor, limits._replace(binds=size.placed - 1)
    )
    with patch.object(rowscope._Keys, "emit", side_effect=AssertionError("oversize emitted")):
        assert statement(model=FieldCollection, slots=slots)[1] == "size"


@STRUCTURE
@pytest.mark.parametrize("copies", [False, True])
def test_estimate_is_not_below_what_is_emitted(linked, monkeypatch, copies):
    monkeypatch.setattr(ctes, "counts_cte_copies", lambda _: copies)
    for action in FORMS:
        kept = statement(action, allow_keep=False)[0]
        size = kept.row_size
        assert size.named >= len(kept.params), action
        sql, params = kept._alone(*kept._bind(kept.params), second=True)
        assert size.placed >= len(params), action
        assert size.nesting >= ctes._levels(sql, [])[0], action
        assert size.cursors >= len(ctes._FROM_ITEM.findall(sql)), action


@STRUCTURE
@pytest.mark.parametrize("flags", [True, False])
def test_composed_size_and_shared_lookup(flags, monkeypatch):
    # With row flags disabled, the event's comment is delegated and
    # its manage stays lowered. Both reach the very same viewer lookup.
    if not flags:
        monkeypatch.setattr(rowscope, "_row_flag", lambda *args: False)
    with security_world(SHAPES):
        op = read._Operation.begin(backend(), USER, "default", use_profile=False)
        for vendor in (connection.vendor, "postgresql"):
            with compiler_for(vendor):
                for model in (Doc, GenericEdge):
                    for action in ACTIONS:
                        kept, reason, _ = statement(action, model=model, op=op, allow_keep=False)
                        if reason:
                            assert reason == "size" and model is GenericEdge and action == "read"
                            continue
                        control = statement(action, model=model, op=op, mode="", allow_keep=False)[
                            0
                        ]
                        smaller((kept.sql, len(kept.params)), (control.sql, len(control.params)))
                        sql, params = kept._alone(*kept._bind(kept.params), second=True)
                        size = kept.row_size
                        assert size.named >= scope_binds(kept.params)
                        assert size.placed >= scope_binds(params)
                        assert size.cursors >= len(ctes._FROM_ITEM.findall(sql))
                        assert size.nesting >= ctes._levels(sql, [])[0]


@STRUCTURE
def test_sized_then_refused_carries_nothing(linked, monkeypatch):
    baseline = statement("shared", mode="")[0]
    limits = rowscope._KEY_LIMITS[connection.vendor]
    monkeypatch.setitem(
        rowscope._KEY_LIMITS, connection.vendor, limits._replace(binds=len(baseline.params) // 3)
    )
    with patch.object(rowscope._Keys, "emit", side_effect=AssertionError("oversize emitted")):
        kept, reason, _ = statement("shared")
        assert reason == "size"
        assert (kept.body, kept.definitions, kept.params) == (
            baseline.body,
            baseline.definitions,
            baseline.params,
        )


@STRUCTURE
@pytest.mark.contract("KEYS.exact-kinds")
def test_refusal_is_not_paid_twice(linked, settings, monkeypatch):
    settings.REBAC_ACTOR_PROFILES = True
    monkeypatch.setattr(read, "_PROFILE_ROWS", 1)
    limits = rowscope._KEY_LIMITS[connection.vendor]
    monkeypatch.setitem(rowscope._KEY_LIMITS, connection.vendor, limits._replace(binds=8))
    with evaluator_scope():
        query = prepared("optional")
        with capture(False) as (_, control):
            expected = list(query.all())
        with capture() as (counts, sent):
            assert list(query.all()) == expected
            with patch.object(
                rowscope._Keys, "__init__", side_effect=AssertionError("repeated description")
            ):
                assert list(query.all()) == expected
        assert not counts.facts and counts.dispatched == {
            (DOC, "optional", "root", "compiled:size"): 2
        }
        assert sent == control[-1:] * 2


@EQUAL
@STRUCTURE
@pytest.mark.parametrize("action", ["owner", "all_present"])
def test_delegated_attribute_and_existing_rows(linked, action):
    text = (
        LINKS.replace(
            "relation previous:",
            'relation named: auth/user // rebac:attribute={"field":"id"}\n    relation previous:',
        )
        .replace(
            "permission edit =",
            "permission owned = named\n    permission everyone = (authenticated + read)\n    permission edit =",
        )
        .replace(
            "permission again =",
            "permission owner = folder->owned\n    permission all_present = ptr->everyone\n    permission again =",
        )
    )
    install_schema(text)
    with evaluator_scope():
        for actor in (USER, OTHER, USER, OTHER):
            with capture(False):
                expected = sweep(actor, action, ids=IDS)
            with capture() as (counts, _):
                assert sweep(actor, action, ids=IDS) == expected
            assert expected[1] == ({1, 2} if action == "all_present" else {int(actor.subject_id)})
            assert all(key[-1].startswith("lowered") for key in counts.dispatched)
    for vendor in (connection.vendor, "postgresql"):
        op = read._Operation.begin(backend(), USER, "default", use_profile=False)
        with compiler_for(vendor):
            original = statement(action, mode="", op=op, allow_keep=False)[0]
            kept = statement(action, op=op, allow_keep=False)[0]
            smaller((kept.sql, len(kept.params)), (original.sql, len(original.params)))


@STRUCTURE
@pytest.mark.contract("KEYS.present-types")
def test_presence_does_not_enter_the_target(linked):
    install_schema(
        LINKS.replace(
            "permission combined =",
            """
    relation missing: tree/node // rebac:field=generic_parent
    permission inner = ((missing->listed + generic) - viewer)
    permission nested = parent_doc->inner
    permission combined =""",
        )
        + "\ndefinition tree/node { relation listed: auth/user }"
    )
    with evaluator_scope():
        with capture(False) as (_, control):
            expected = list(rows(action="nested"))
        with capture() as (counts, sent):
            assert list(rows(action="nested")) == expected
        assert not counts.facts and delegated(counts)
        assert TreeNode._meta.db_table in control[-1][0] and TreeNode._meta.db_table in sent[-1][0]


@STRUCTURE
@pytest.mark.parametrize("slots", [1, 16, 256])
def test_json_binds_inside_delegated_definition(linked, slots):
    install_schema("""
        definition auth/user {}
        definition spec/flag_row {
            relation viewer: auth/user
            relation blocked: auth/user
            relation flag: spec/flag_row // rebac:const={"target_id":"x","filters":{"data__mark":true}}
            permission yes = authenticated
            permission access = (viewer - flag->yes)
            permission read = (access - blocked)
        }
        definition spec/doc {
            relation flag: spec/flag_row // rebac:field=generic_parent
            permission read = flag->read
        }
    """)
    op = read._Operation.begin(backend(), USER, "default", use_profile=False)
    for vendor in (connection.vendor, "postgresql"):
        with compiler_for(vendor):
            control = statement(slots=slots, mode="", op=op, allow_keep=False)[0]
            kept = statement(slots=slots, op=op, allow_keep=False)[0]
            assert kept.row_size.named == scope_binds(kept.params)
            assert kept.row_size.named > slots + 6
            smaller((kept.sql, len(kept.params)), (control.sql, len(control.params)))
