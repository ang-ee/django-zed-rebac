"""Delegation is planned at a field target's row, separately on each path."""

import json
from collections import Counter

import pytest
from django.test import override_settings

from rebac import backend, evaluator_scope, rowscope
from rebac.compile import read
from rebac.compile.program import CompileProgram
from rebac.composition import ArmTag, TaggedComposition
from rebac.schema import parse_zed
from spec.app.models import Doc, Folder, GenericEdge, TreeNode, TreeNullable
from spec.row_keys import DOC, OTHER, USER, capture, compare, rows, sweep
from spec.row_keys import compiled_candidates as compiled_candidates
from spec.scenarios.data import Row
from spec.scenarios.library import materialize
from spec.scenarios.review import edge, subject, world
from spec.security import security_world
from spec.surfaces.spicedb import SpiceDB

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
