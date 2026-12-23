"""Proposal 0030. Stored lookups, key paths, constants and the two fallback decisions."""

import json
import re
from collections import Counter
from io import StringIO
from unittest.mock import PropertyMock, patch

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection
from django.db.models import Count, Exists, OuterRef
from django.test import override_settings

from rebac import (
    ObjectRef,
    RelationshipTuple,
    SchemaError,
    SubjectRef,
    app_settings,
    backend,
    evaluator_scope,
    rowscope,
    system_context,
    write_relationships,
)
from rebac._id import integer_primary_key
from rebac.actors import anonymous_actor
from rebac.backends import reset_backend
from rebac.compile import read
from rebac.models import SchemaOverride, SchemaPermission, active_relationship_model
from rebac.schema import ParseError, parse_zed
from rebac.schema.ast import AllowedSubject
from rebac.testing import count_scopes
from spec.app.models import (
    CodedFolder,
    Doc,
    FlagRow,
    Folder,
    FolderProfile,
    LooseRef,
    TreeChild,
    TreeNode,
    WriteTask,
)
from spec.databases import route_to
from spec.row_keys import DOC, IDS, OTHER, READ, USER, capture, compare, rows, sweep
from spec.row_keys import compiled_candidates as compiled_candidates
from spec.scenarios.data import Row
from spec.scenarios.library import materialize
from spec.scenarios.review import edge, subject, world
from spec.security import security_world
from spec.surfaces.spicedb import SpiceDB

pytestmark = pytest.mark.django_db(transaction=True)
DIRECT = """
definition auth/user {}
definition spec/doc {
    relation viewer: auth/user
    permission read = viewer
}
"""
DIRECT_UNION = """
definition auth/user {}
definition spec/doc {
    relation viewer: auth/user
    relation editor: auth/user
    permission read = (viewer + editor)
}
"""
STORED = """
definition auth/user {}
definition spec/team {
    relation member: auth/user
}
definition spec/role {
    relation member: spec/team#member
}
definition spec/shelf {
    relation viewer: auth/user
    permission open = viewer
}
definition spec/doc {
    relation viewer: auth/user
    relation public_viewer: auth/user:*
    relation team: spec/team#member
    relation role: spec/role#member
    relation shelf: spec/shelf
    relation alternate: spec/shelf
    permission direct = viewer
    permission public_read = public_viewer
    permission grouped = team
    permission via_role = role
    permission via_arrow = shelf->open
    permission either = direct + grouped
    permission both = direct & grouped
    permission empty = direct & nil
    permission shared = (shelf->open + alternate->open)
    permission read = (either + via_role) + via_arrow
}
"""
FACTS = (
    "spec/doc:1#viewer@auth/user:1",
    "spec/doc:2#viewer@auth/user:2",
    "spec/doc:3#public_viewer@auth/user:*",
    "spec/team:group#member@auth/user:1",
    "spec/doc:1#team@spec/team:group#member",
    "spec/doc:2#team@spec/team:group#member",
    "spec/role:staff#member@spec/team:group#member",
    "spec/doc:3#role@spec/role:staff#member",
    "spec/doc:4#shelf@spec/shelf:virtual",
    "spec/doc:3#alternate@spec/shelf:virtual",
    "spec/shelf:virtual#viewer@auth/user:1",
)

PATHS = """
definition auth/user {}
definition spec/role {
    relation member: auth/user
}
definition spec/folder {
    relation viewer: auth/user
    relation delegate: auth/user
    relation ancestor: spec/folder // rebac:field=parent
    relation admin: spec/role // rebac:const=admin
    permission visible = (viewer + delegate)
    permission inherited = ancestor->viewer
    permission privileged = admin->member
}
definition spec/doc {
    relation share: auth/user
    relation folder: spec/folder // rebac:field=folder
    relation special: spec/folder // rebac:field={"path":"folder","filters":{"label":"doc-1"}}
    relation linked: spec/folder
    relation admin: spec/role // rebac:const=admin
    relation chosen: spec/role // rebac:const={"target_id":"admin","filters":{"label":"doc-1"}}
    relation favorite: auth/user // rebac:const=1
    relation marked: auth/user // rebac:const={"target_id":"1","filters":{"label":"doc-2"}}
    permission forward = folder->viewer
    permission through_union = folder->visible
    permission two_keys = folder->inherited
    permission wire_then_key = linked->inherited
    permission filtered = special->viewer
    permission fixed = admin->member
    permission nested = folder->privileged
    permission filtered_fixed = chosen->member
    permission fixed_actor = favorite
    permission filtered_actor = marked
    permission read = (share + folder->viewer)
}
"""
ADMIN = RelationshipTuple(ObjectRef("spec/role", "admin"), "member", USER)
FLAG_ROW = "spec/flag_row"
ROW_FLAG = """
definition auth/user {}
definition spec/flag_row {
    relation viewer: auth/user
    relation blocked: spec/flag_row // rebac:const={"target_id":"restricted","filters":FILTERS}
    permission row_flag = authenticated
    permission read = (viewer - blocked->row_flag)
    permission plain = viewer
}
"""
FLAG_FILTERS = [
    ({"hidden": True}, {1}),
    ({"flag": 1}, {1}),
    ({"flag__isnull": True}, {2, 4}),
    ({"data__mark": True}, {3}),
    ({"data__mark": None}, {1}),
    ({"data": None}, {4}),
    ({"rid__in": "12"}, {1, 2}),
    ({"rid__in": ""}, set()),
]


def path_world():
    # These are the independent SpiceDB edges for the model columns below.
    projected = [
        "spec/folder:1#ancestor@spec/folder:2",
        "spec/folder:1#admin@spec/role:admin",
        "spec/folder:2#admin@spec/role:admin",
        "spec/doc:1#folder@spec/folder:1",
        "spec/doc:2#folder@spec/folder:1",
        "spec/doc:3#folder@spec/folder:2",
        "spec/doc:1#special@spec/folder:1",
        "spec/doc:1#chosen@spec/role:admin",
        "spec/doc:2#marked@auth/user:1",
        *(f"spec/doc:{i}#admin@spec/role:admin" for i in IDS),
        *(f"spec/doc:{i}#favorite@auth/user:1" for i in IDS),
    ]
    return world(
        PATHS,
        [
            edge("spec/folder:1#viewer@auth/user:1"),
            edge("spec/folder:2#viewer@auth/user:2"),
            edge("spec/folder:2#delegate@auth/user:1"),
            edge("spec/doc:4#share@auth/user:1"),
            edge("spec/doc:4#linked@spec/folder:1"),
            edge("spec/role:admin#member@auth/user:1"),
        ],
        [
            Row("spec/folder", "1", parent="2"),
            Row("spec/folder", "2"),
            Row(DOC, "1", folder="1"),
            Row(DOC, "2", folder="1"),
            Row(DOC, "3", folder="2"),
            Row(DOC, "4"),
        ],
        projected=[edge(fact) for fact in projected],
    )


def stored_world():
    return world(STORED, [edge(fact) for fact in FACTS], [Row(DOC, i) for i in IDS])


@pytest.mark.contract(
    "KEYS.equal-rows",
    "SEM.direct-relation",
    "SEM.subject-set",
    "SEM.arrow-stored",
    "SEM.union",
    "SEM.intersection",
    "SEM.wildcard-concrete",
    "SURF.held-equals-check",
)
@pytest.mark.spicedb
def test_stored_cold_and_warm(oracle_channel):
    scenario = stored_world()
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), evaluator_scope():
        for action in (
            "direct",
            "public_read",
            "grouped",
            "via_role",
            "via_arrow",
            "either",
            "both",
            "empty",
            "shared",
            "read",
        ):
            for actor in (USER, OTHER, USER, OTHER):
                expected = {i for i in IDS if oracle.check(subject(str(actor)), action, DOC, i)}
                with override_settings(REBAC_ROW_SCOPE=False):
                    control = sweep(actor, action)
                with override_settings(REBAC_ROW_SCOPE="keys"), count_scopes() as counts:
                    result = sweep(actor, action)
                ids = set(map(int, expected))
                assert (
                    result
                    == control
                    == (Counter(ids), ids, len(ids), bool(ids), expected, expected)
                ), (actor, action)
                if action == "empty" or (
                    app_settings.REBAC_ACTOR_PROFILES
                    and actor == OTHER
                    and action in {"grouped", "via_role", "via_arrow", "both", "shared"}
                ):
                    assert counts.no_scope[DOC, action, "root", "empty"] == 4
                    assert counts.dispatched == {(DOC, action, "candidates", "lowered"): 2}
                    continue
                assert counts.dispatched == {
                    (DOC, action, "root", "lowered"): 4,
                    (DOC, action, "candidates", "lowered"): 2,
                }


@pytest.mark.contract("KEYS.equal-rows", "SEM.field-forward", "SEM.field-null", "SEM.union")
@pytest.mark.spicedb
def test_key_paths_and_constants_cold_and_warm(oracle_channel):
    scenario = path_world()
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), evaluator_scope():
        for action in (
            "forward",
            "through_union",
            "two_keys",
            "wire_then_key",
            "filtered",
            "fixed",
            "nested",
            "filtered_fixed",
            "fixed_actor",
            "filtered_actor",
            "read",
        ):
            for actor in (USER, OTHER, USER, OTHER):
                held = {i for i in IDS if oracle.check(subject(str(actor)), action, DOC, i)}
                with override_settings(REBAC_ROW_SCOPE=False):
                    control = sweep(actor, action, ids=IDS)
                with override_settings(REBAC_ROW_SCOPE="keys"), count_scopes() as counts:
                    result = sweep(actor, action, ids=IDS)
                ids = set(map(int, held))
                assert result == control == (Counter(ids), ids, len(ids), bool(ids), held, held), (
                    actor,
                    action,
                )
                if actor == OTHER and (
                    action in {"fixed_actor", "filtered_actor"}
                    or (
                        app_settings.REBAC_ACTOR_PROFILES
                        and action in {"fixed", "nested", "filtered_fixed"}
                    )
                ):
                    assert counts.no_scope == {(DOC, action, "root", "empty"): 4}
                    assert counts.dispatched == {(DOC, action, "candidates", "lowered"): 2}
                    continue
                assert counts.dispatched == {
                    (DOC, action, "root", "lowered"): 4,
                    (DOC, action, "candidates", "lowered"): 2,
                }


@pytest.mark.contract("KEYS.equal-rows", "SEM.field-forward", "IDENT.non-canonical-wire-id")
@pytest.mark.spicedb
def test_owner_column_uses_canonical_bound_actor(oracle_channel):
    text = """
    definition auth/user {}
    definition writes/task {
        relation owner: auth/user // rebac:field=asker
        permission read = owner
    }
    """
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(
        world(
            text,
            projected=[
                edge("writes/task:1#owner@auth/user:1"),
                edge("writes/task:2#owner@auth/user:2"),
            ],
        )
    )
    with security_world(text), evaluator_scope():
        with system_context(reason="nullable actor columns"):
            for pk in (1, 2):
                get_user_model().objects.create(pk=pk, username=f"subject-{pk}")
                WriteTask.objects.create(pk=pk, asker_id=pk)
            WriteTask.objects.create(pk=3)
        noncanonical = SubjectRef.of("auth/user", "01")
        for actor in (USER, OTHER, noncanonical, USER, OTHER, noncanonical):
            held = {
                i for i in IDS[:3] if oracle.check(subject(str(actor)), "read", "writes/task", i)
            }
            with capture(False):
                control = sweep(actor, "read", model=WriteTask, ids=IDS[:3])
            with capture() as (counts, _):
                result = sweep(actor, "read", model=WriteTask, ids=IDS[:3])
            ids = set(map(int, held))
            assert result == control == (Counter(ids), ids, len(ids), bool(ids), held, held)
            if actor == noncanonical:
                assert counts.no_scope == {("writes/task", "read", "root", "empty"): 4}
                assert counts.dispatched == {("writes/task", "read", "candidates", "lowered"): 2}
                continue
            assert counts.dispatched == {
                ("writes/task", "read", "root", "lowered"): 4,
                ("writes/task", "read", "candidates", "lowered"): 2,
            }


@pytest.mark.contract("KEYS.structure", "KEYS.equal-rows")
@pytest.mark.parametrize(
    ("action", "actor", "expected"),
    [
        ("read", USER, [1, 2, 4]),
        ("forward", USER, [1, 2]),
        ("through_union", USER, [1, 2, 3]),
        ("two_keys", OTHER, [1, 2]),
        ("wire_then_key", OTHER, [4]),
        ("filtered", USER, [1]),
        ("fixed", USER, [1, 2, 3, 4]),
        ("nested", USER, [1, 2, 3]),
        ("filtered_fixed", USER, [1]),
        ("fixed_actor", OTHER, []),
        ("filtered_actor", USER, [2]),
    ],
)
def test_key_and_constant_size(action, actor, expected):
    with materialize(path_world()):
        with capture(False) as (_, compiled):
            assert list(rows(actor, action)) == expected
        with capture() as (counts, lowered):
            assert list(rows(actor, action)) == expected
    if action == "fixed_actor":
        assert counts.no_scope == {(DOC, action, "root", "empty"): 1}
        assert not lowered and not counts.dispatched
        assert len(compiled) == 1
        return
    assert counts.dispatched == {(DOC, action, "root", "lowered"): 1}
    [(original, original_binds)] = compiled
    [(sql, binds)] = lowered
    assert len(sql.encode()) <= len(original.encode())
    assert binds <= original_binds
    arms = json.loads(counts.json_lines())["arms"]
    if action == "read":
        assert "rebac_schemageneration" in sql
        assert len(re.findall(r'\bFROM ["`]rebac_relationship(?:registry)?["`]', sql)) == 2
        assert "rebac_ids_" not in sql and Folder._meta.db_table not in sql
        # django-cte spells even a nonrecursive fence WITH RECURSIVE.
        assert all("rebac_fence_" in name for name in re.findall(r'["`](\w+)["`] AS \(', sql))
        assert {arm["kind"] for arm in arms} == {
            "spec/doc#share",
            "spec/doc#folder->viewer",
            "spec/folder#viewer",
        }
    if action in ("fixed", "nested", "filtered_fixed"):
        assert [arm["label"] for arm in arms].count("kept:witness") == 1
        assert "rebac_relationship" in sql


@pytest.mark.contract("KEYS.grants-in-statement", "KEYS.equal-rows")
@pytest.mark.parametrize("action", ["fixed", "nested", "filtered_fixed"])
def test_fixed_target_rechecks_membership(action):
    with materialize(path_world()), evaluator_scope():
        prepared = rows(action=action).scoped()
        with capture():
            assert list(prepared.all())
        backend().delete_relationship(ADMIN)
        with capture(False):
            assert not list(prepared.all())
        with capture() as (counts, _):
            assert not list(prepared.all())
        assert counts.dispatched == {(DOC, action, "embedded", "lowered"): 1}


@pytest.mark.contract("KEYS.grants-in-statement", "KEYS.equal-rows")
@pytest.mark.spicedb
def test_live_attribute_behind_fixed_target(oracle_channel):
    text = """
    definition auth/user {}
    definition spec/audience {
        relation member: auth/user // rebac:attribute={"field":"is_active","resource":"current","value":true}
    }
    definition spec/doc {
        relation active: spec/audience // rebac:const=current
        permission read = active->member
    }
    """
    scenario = world(
        text,
        rows=[Row(DOC, i) for i in IDS],
        projected=[
            edge("spec/audience:current#member@auth/user:1"),
            *(edge(f"spec/doc:{i}#active@spec/audience:current") for i in IDS),
        ],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), evaluator_scope():
        with system_context(reason="initial audience"):
            get_user_model().objects.exclude(pk=1).update(is_active=False)
        for actor in (USER, OTHER, USER, OTHER):
            held = {i for i in IDS if oracle.check(subject(str(actor)), "read", DOC, i)}
            with capture(False):
                control = sweep(actor, "read", ids=IDS)
            with capture() as (counts, _):
                ids = set(map(int, held))
                assert (
                    sweep(actor, "read", ids=IDS)
                    == control
                    == (Counter(ids), ids, len(ids), bool(ids), held, held)
                )
            assert counts.dispatched == {
                (*READ, "root", "lowered"): 4,
                (*READ, "candidates", "lowered"): 2,
            }
        prepared = rows().scoped()
        for active in (True, False, True):
            with system_context(reason="change live audience"):
                get_user_model().objects.filter(pk=1).update(is_active=active)
            with capture(False):
                control = list(prepared.all())
            with capture() as (counts, _):
                assert list(prepared.all()) == control == ([1, 2, 3, 4] if active else [])
            assert counts.dispatched == {(*READ, "embedded", "lowered"): 1}
            assert json.loads(counts.json_lines())["arms"] == [
                {"kind": "spec/doc#active->member", "label": "kept:witness"}
            ]


@pytest.mark.contract("KEYS.equal-rows", "KEYS.structure")
def test_fixed_and_builtins():
    policy = """
    definition spec/person {}
    definition spec/doc {
        relation fixed: spec/person:alice
        permission read = fixed
        permission all_users = authenticated + fixed
        permission nobody = anonymous & fixed
    }
    """
    alice, bob = (SubjectRef.of("spec/person", name) for name in ("alice", "bob"))
    with security_world(policy):
        with system_context(reason="fixed subject fixture"):
            Doc.objects.bulk_create([Doc(pk=1), Doc(pk=2)])
        write_relationships([RelationshipTuple(ObjectRef(DOC, "1"), "fixed", alice)])
        for actor in (alice, bob, alice):
            with capture(False):
                control = sweep(actor, "read")
            with capture() as (counts, _):
                assert sweep(actor, "read") == control
                assert control[1] == ({1} if actor == alice else set())
                assert list(rows(actor, "all_users")) == [1, 2]
                assert not list(rows(actor, "nobody"))
            assert all(key[-1] == "lowered" for key in counts.dispatched)


@pytest.mark.contract("KEYS.grants-in-statement")
@pytest.mark.parametrize(
    ("action", "revoked", "lost"),
    [
        ("direct", 0, 1),
        ("grouped", 3, 2),
        ("via_role", 3, 3),
        ("via_role", 6, 3),
        ("via_role", 7, 3),
        ("via_arrow", 8, 4),
        ("via_arrow", 10, 4),
    ],
)
def test_revoke_each_live_edge(action, revoked, lost):
    scenario = stored_world()
    with materialize(scenario), override_settings(REBAC_ROW_SCOPE="keys"), evaluator_scope():
        pinned = read.scope_expression(
            backend=backend(), model=Doc, action=action, actor=USER, using="default", origin="root"
        )
        prepared = Doc._base_manager.filter(pinned).values_list("pk", flat=True)
        assert lost in prepared.all()
        fact = scenario.facts[revoked]
        backend().delete_relationship(
            RelationshipTuple(
                ObjectRef(fact.type, fact.id),
                fact.relation,
                SubjectRef.of(fact.subject.type, fact.subject.id, fact.subject.relation),
            )
        )
        with count_scopes() as counts:
            assert lost not in prepared
        if revoked == 8 or not app_settings.REBAC_ACTOR_PROFILES:
            # A stored link is read live. The profile only rules out the
            # terminal viewer, which this reader still holds.
            assert counts.dispatched == {(DOC, action, "root", "lowered"): 1}
        else:
            assert not counts.dispatched
            assert counts.no_scope == {(DOC, action, "root", "empty"): 1}


@pytest.mark.contract("KEYS.grants-in-statement", "KEYS.embedded-reference")
def test_nested_all_keeps_live_link():
    policy = STORED.replace("permission open = viewer", "permission open = authenticated")
    with security_world(policy), override_settings(REBAC_ROW_SCOPE="keys"):
        with system_context(reason="stored link to a tuple-only object"):
            Doc.objects.bulk_create([Doc(pk=1), Doc(pk=2)])
        link = RelationshipTuple(
            ObjectRef(DOC, "1"), "shelf", SubjectRef.of("spec/shelf", "virtual")
        )
        write_relationships([link])
        selection = rows(action="via_arrow").scoped()
        with count_scopes() as counts:
            assert list(selection.all()) == [1]
            backend().delete_relationship(link)
            assert list(selection) == []
        assert counts.dispatched == {(DOC, "via_arrow", "embedded", "lowered"): 2}


@pytest.mark.contract("KEYS.equal-rows", "IDENT.non-canonical-wire-id")
def test_bad_wire_ids_do_not_coerce():
    with security_world(DIRECT):
        with system_context(reason="identity fixture"):
            Doc.objects.bulk_create([Doc(pk=1), Doc(pk=2), Doc(pk=3)])
        for resource, wire in [
            (DOC, "01"),
            (DOC, ""),
            (DOC, "+1"),
            (DOC, "abc"),
            (DOC, "9223372036854775808"),
            (DOC, "2"),
            ("spec/other", "3"),
        ]:
            active_relationship_model().objects.create(
                resource_type=resource,
                resource_id=wire,
                relation="viewer",
                subject_type="auth/user",
                subject_id="1",
            )

        def run():
            return list(rows()), backend().held(
                subject=USER,
                resource_type=DOC,
                action="read",
                ids=["1", "2", "3", "01", "", "abc", "+1"],
            )

        with capture(False):
            control = run()
        with capture() as (counts, _):
            assert run() == control == ([2], {"2"})
        assert counts.dispatched[(*READ, "root", "lowered")] == 1
        assert counts.dispatched[(*READ, "candidates", "lowered")] == 1


@pytest.mark.contract("KEYS.structure", "KEYS.equal-rows")
def test_inline_structure_kept_and_rebound():
    with materialize(stored_world()), capture() as (counts, statements):
        for actor in (USER, OTHER, USER):
            assert list(rows(actor, "direct")) == [int(actor.subject_id)]
    assert counts.dispatched == {(DOC, "direct", "root", "lowered"): 3}
    assert {"builds": 1, "hits": 2, "evictions": 0}.items() <= counts.statements.items()
    assert len(statements) == 3
    for sql, _ in statements:
        assert "rebac_schemageneration" in sql
        assert len(re.findall(r'\bFROM ["\x60]rebac_relationship(?:registry)?["\x60]', sql)) == 1
        assert "rebac_ids_" not in sql
        assert all("rebac_fence_" in name for name in re.findall(r'["\x60](\w+)["\x60] AS \(', sql))
    for event in map(json.loads, counts.json_lines().splitlines()):
        assert event["arms"] == [{"kind": "spec/doc#viewer", "label": "kept:unknown"}]


@pytest.mark.contract("KEYS.structure", "KEYS.equal-rows")
@pytest.mark.parametrize("zed", [DIRECT, DIRECT_UNION], ids=["direct", "union"])
def test_inline_conversion_size(zed):
    # The two direct relations have identical shapes. The compiler shares
    # their lookup, so the union must also fit in one guarded projection.
    names = ["viewer"] if zed == DIRECT else ["viewer", "editor"]
    facts = [edge(f"{DOC}:{i}#{name}@auth/user:1") for i, name in enumerate(names, 1)]
    with materialize(world(zed, facts, [Row(DOC, i) for i in IDS])):
        with capture(False) as (_, compiled):
            expected = list(rows())
        with capture() as (counts, lowered):
            assert list(rows()) == expected == list(range(1, len(names) + 1))
    assert counts.dispatched == {(*READ, "root", "lowered"): 1}
    event = json.loads(counts.json_lines())
    assert sorted(arm["kind"] for arm in event["arms"]) == sorted(f"{DOC}#{n}" for n in names)
    [(original, original_binds)] = compiled
    [(sql, binds)] = lowered
    assert "rebac_ids_" not in sql
    assert len(re.findall(r'\bFROM ["`]rebac_relationship(?:registry)?["`]', sql)) == 1
    assert len(sql.encode()) <= len(original.encode())
    assert binds <= original_binds


@pytest.mark.contract("KEYS.structure", "KEYS.equal-rows")
def test_diamond_names_the_shared_target_once():
    with materialize(stored_world()), evaluator_scope():
        with capture() as (counts, statements):
            assert list(rows(action="shared")) == [3, 4]
    sql = statements[-1][0]
    assert len(re.findall(r'\bFROM ["\x60]rebac_relationship(?:registry)?["\x60]', sql)) == 3
    assert "rebac_ids_" in sql
    event = json.loads(counts.json_lines())
    assert Counter(arm["kind"] for arm in event["arms"]) == Counter(
        ["spec/doc#shelf->open", "spec/doc#alternate->open", "spec/shelf#viewer"]
    )
    assert {arm["label"] for arm in event["arms"]} == {"needed"}


def policy(body, *others):
    return "\n".join(["definition auth/user {}", *others, "definition spec/doc {", body, "}"])


@pytest.mark.contract(
    "KEYS.row-flag",
    "KEYS.equal-rows",
    "KEYS.structure",
    "KEYS.embedded-reference",
    "KEYS.fallback",
    "SEM.const-filtered",
    "SEM.exclusion",
)
@pytest.mark.spicedb
@pytest.mark.parametrize(
    ("filters", "blocked"),
    FLAG_FILTERS,
    ids=["required", "nullable", "isnull", "json-key", "json-null", "sql-null", "in", "empty-in"],
)
def test_row_flag(oracle_channel, monkeypatch, filters, blocked):
    text = ROW_FLAG.replace("FILTERS", json.dumps(filters, sort_keys=True))
    grants = [(i, USER) for i in IDS] + [("2", OTHER), ("3", OTHER)]
    # Project the expected edges independently. For our two plain readers,
    # SpiceDB's user wildcard on the fixed object represents authenticated.
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(
        world(
            text.replace("permission row_flag = authenticated", "relation row_flag: auth/user:*"),
            [edge(f"{FLAG_ROW}:{i}#viewer@{actor}") for i, actor in grants],
            projected=[
                edge(f"{FLAG_ROW}:restricted#row_flag@auth/user:*"),
                *(edge(f"{FLAG_ROW}:{i}#blocked@{FLAG_ROW}:restricted") for i in sorted(blocked)),
            ],
        )
    )

    def run(actor):
        inner = rows(actor, model=FlagRow)
        outer = FlagRow._base_manager.order_by("pk").values_list("pk", flat=True)
        return (
            sweep(actor, "read", model=FlagRow, ids=IDS),
            list(outer.exclude(pk__in=inner)),
            list(
                outer.annotate(
                    total=Count("pk", filter=Exists(inner.filter(pk=OuterRef("pk"))))
                ).filter(total=0)
            ),
        )

    key = (FLAG_ROW, "read")
    with security_world(text):
        with system_context(reason="row flag columns"):
            FlagRow.objects.bulk_create(
                [
                    FlagRow(pk=1, rid=1, hidden=True, flag=1, data={"mark": None}),
                    FlagRow(pk=2, rid=2, flag=None, data={}),
                    FlagRow(pk=3, rid=3, flag=0, data={"mark": True}),
                    FlagRow(pk=4, rid=4, flag=None, data=None),
                ]
            )
        write_relationships(
            RelationshipTuple(ObjectRef(FLAG_ROW, i), "viewer", actor) for i, actor in grants
        )
        with evaluator_scope():
            for actor in (USER, OTHER, USER, OTHER):
                held = {i for i in IDS if oracle.check(subject(str(actor)), "read", FLAG_ROW, i)}
                ids = set(map(int, held))
                denied = sorted(set(map(int, IDS)) - ids)
                with capture(False):
                    control = run(actor)
                with capture() as (counts, _):
                    assert (
                        run(actor)
                        == control
                        == ((Counter(ids), ids, len(ids), bool(ids), held, held), denied, denied)
                    )
                assert counts.dispatched == {
                    (*key, "root", "lowered"): 4,
                    (*key, "candidates", "lowered"): 2,
                    # The zero-count expression is in both SELECT and HAVING.
                    (*key, "embedded", "lowered"): 3,
                }

        def root():
            return list(rows(model=FlagRow))

        with capture(False) as (_, compiled):
            control = root()
        with capture() as (counts, lowered):
            assert root() == control == sorted(set(range(1, 5)) - blocked)
        [(original, original_binds)] = compiled
        [(sql, binds)] = lowered
        assert len(sql.encode()) <= len(original.encode())
        assert binds <= original_binds
        assert counts.dispatched == {(*key, "root", "lowered"): 1}
        if blocked:
            assert sql.upper().count("COALESCE(") == 1
            assert {"kind": f"{FLAG_ROW}#blocked->row_flag", "label": "needed"} in json.loads(
                counts.json_lines()
            )["arms"]
        # Use actual parameters at dispatch, including every copy of a JSON path.
        limits = rowscope._KEY_LIMITS[connection.vendor]
        monkeypatch.setitem(rowscope._KEY_LIMITS, connection.vendor, limits._replace(binds=binds))
        with capture() as (counts, _):
            assert root() == control
        assert counts.dispatched == {(*key, "root", "lowered"): 1}
        monkeypatch.setitem(
            rowscope._KEY_LIMITS, connection.vendor, limits._replace(binds=binds - 1)
        )
        with patch.object(rowscope._Keys, "emit", side_effect=AssertionError("oversize emitted")):
            assert compare("size", root, key=key) == control


@pytest.mark.contract("KEYS.row-flag")
def test_row_flag_rejects_array_filter():
    with pytest.raises(ParseError, match="JSON scalars"):
        parse_zed(ROW_FLAG.replace("FILTERS", '{"rid__in":[1,2]}'))


@pytest.mark.contract("KEYS.row-flag", "KEYS.fallback")
@pytest.mark.parametrize("identity", ["rid", "flag"], ids=["shared", "unique-nullable"])
def test_row_flag_requires_unique_non_null_identity(monkeypatch, identity):
    monkeypatch.setattr(FlagRow._meta, "rebac_id_attr", identity, raising=False)
    text = ROW_FLAG.replace("FILTERS", '{"flag":1}').replace("viewer -", "authenticated -")
    with security_world(text):
        with system_context(reason="one flagged occurrence of a shared identity"):
            FlagRow.objects.bulk_create([FlagRow(pk=1, rid=7, flag=1), FlagRow(pk=2, rid=7)])
        # The compiler anti-joins by rid. Letting the second row survive
        # locally would project 7, admitting both rows through the outer IN.
        assert compare("exclusion", lambda: list(rows(model=FlagRow)), key=(FLAG_ROW, "read")) == []


@pytest.mark.contract("KEYS.row-flag", "KEYS.fallback")
@pytest.mark.parametrize(
    "target",
    ["open->member", "open->indirect", "open->nested", "another->row_flag"],
)
def test_non_flag_subtraction_stays_compiled(target):
    text = policy(f"""
        relation member: auth/user
        relation open: spec/doc // rebac:const={{"target_id":"99","filters":{{"label":"doc-1"}}}}
        relation another: spec/doc // rebac:const=99
        permission row_flag = authenticated
        permission indirect = (member + authenticated)
        permission nested = (authenticated - anonymous)
        permission read = (authenticated - {target})
    """)
    with materialize(world(text, [edge("spec/doc:99#member@auth/user:1")], [Row(DOC, "1")])):
        if target == "another->row_flag":
            with capture() as (counts, sent):
                assert list(rows()) == []
            assert not sent and counts.no_scope == {(*READ, "root", "empty"): 1}
            assert compare("exclusion", lambda: list(rows().scoped()), origin="embedded") == []
            return
        assert compare("exclusion") == []


@pytest.mark.contract("KEYS.row-flag", "KEYS.fallback", "KEYS.grants-in-statement")
def test_row_flag_keeps_actor_link_and_live_filter():
    text = policy("""
        relation blocked: spec/doc // rebac:const={"target_id":"hidden","filters":{"label":"doc-1"}}
        relation parent: spec/doc // rebac:field=parent
        relation linked: spec/doc
        permission everyone = (authenticated + anonymous)
        permission row_flag = (everyone & authenticated)
        permission never = (anonymous + nil)
        permission read = (everyone - blocked->row_flag)
        permission unchanged = (everyone - blocked->never)
        permission via_key = parent->read
        permission via_false = parent->unchanged
        permission via_wire = linked->read
    """)
    scenario = world(
        text,
        [edge("spec/doc:1#linked@spec/doc:99")],
        [Row(DOC, "1"), Row(DOC, "2", parent="1"), Row(DOC, "3", parent="2")],
    )
    with materialize(scenario):
        assert compare("subject-shape", lambda: list(rows(anonymous_actor()))) == [1, 2, 3]
        # A wire target can exist only in tuples. Requiring a model row here
        # would drop the live link to 99.
        assert compare(
            "exclusion", lambda: list(rows(action="via_wire")), key=(DOC, "via_wire")
        ) == [1]
        for action, expected in [
            ("read", [2, 3]),
            ("unchanged", [1, 2, 3]),
            ("via_key", [3]),
            ("via_false", [2, 3]),
        ]:
            with capture(False) as (_, compiled):
                control = list(rows(action=action))
            with capture() as (counts, sent):
                assert list(rows(action=action)) == control == expected
            assert counts.dispatched == {(DOC, action, "root", "lowered"): 1}
            assert len(sent[-1][0].encode()) <= len(compiled[-1][0].encode())
            assert sent[-1][1] <= compiled[-1][1]
            if action == "unchanged":
                assert not json.loads(counts.json_lines())["arms"]
                with capture() as (_, plain):
                    assert list(rows(action="everyone")) == expected
                assert sent == plain
        with capture():
            prepared = rows(action="via_key").scoped()
            assert list(prepared.all()) == [3]
            with system_context(reason="change a source flag after preparation"):
                Doc.objects.filter(pk=1).update(label="visible")
            assert list(prepared.all()) == [2, 3]


GROUP = "definition spec/team { relation member: auth/user }"
VIA = "relation viewer: spec/team#member\npermission read = viewer"
POLICIES = {
    "behind-alias": (
        "exclusion",
        policy("""
        relation viewer: auth/user
        relation banned: auth/user
        permission inner = viewer - banned
        permission read = inner
    """),
    ),
    "recursive": (
        "recursion",
        policy("""
        relation parent: spec/doc
        relation viewer: auth/user
        permission read = (viewer + parent->read)
    """),
    ),
    "aliases": (
        "recursion",
        policy("""
        permission inner = read
        permission read = inner
    """),
    ),
    "caveated-via": (
        "caveat",
        "caveat enabled(ok bool) { ok }\n"
        + policy(
            """
        relation link: spec/team with enabled
        permission read = link->member
    """,
            GROUP,
        ),
    ),
    "expiring-via": (
        "expiry",
        "use expiration\n"
        + policy(
            """
        relation link: spec/team with expiration
        permission read = link->member
    """,
            GROUP,
        ),
    ),
    "unused-target": (
        "exclusion",
        policy(
            """
        relation link: spec/team | spec/role
        permission read = link->member
    """,
            GROUP,
            """definition spec/role {
        relation viewer: auth/user
        permission member = authenticated - viewer
    }""",
        ),
    ),
    "fixed-set": ("subject-shape", policy(VIA.replace("team#", "team:staff#"), GROUP)),
    "fixed-arrow": (
        "subject-shape",
        policy(
            """
        relation link: spec/team:staff
        permission read = link->member
    """,
            GROUP,
        ),
    ),
    "qualified-arrow": (
        "subject-shape",
        policy(VIA.replace("= viewer", "= viewer->member"), GROUP),
    ),
    "third-set": (
        "subject-shape",
        policy(
            VIA,
            """
        definition spec/team { relation member: spec/role#member }
        definition spec/role { relation member: spec/group#member }
        definition spec/group { relation member: auth/user }
    """,
        ),
    ),
    "backed-set": (
        "subject-shape",
        policy(
            VIA.replace("team", "folder"),
            """
        definition spec/folder {
            relation member: auth/user // rebac:const=1
        }
    """,
        ),
    ),
    "attribute": (
        "backing",
        policy("""
        relation viewer: auth/user // rebac:attribute={"field":"id"}
        permission read = viewer
    """),
    ),
    "attribute-also-direct": (
        "backing",
        policy("""
        relation fixed: spec/doc // rebac:const=1
        relation viewer: auth/user // rebac:attribute={"field":"id"}
        permission read = (fixed->viewer + viewer)
    """),
    ),
    "recursive-fixed-target": (
        "recursion",
        policy("""
        relation fixed: spec/doc // rebac:const=1
        relation viewer: auth/user
        permission read = (viewer + fixed->read)
    """),
    ),
}


@pytest.mark.contract("KEYS.fallback")
@pytest.mark.parametrize("case", POLICIES)
def test_original_reach_even_without_rows(case):
    reason, text = POLICIES[case]
    with security_world(text):
        if case == "aliases":
            with capture() as (counts, sent):
                assert list(rows()) == []
            assert not sent and counts.no_scope == {(*READ, "root", "empty"): 1}
            compare(reason, lambda: list(rows().scoped()), origin="embedded")
        else:
            compare(reason)
        with override_settings(REBAC_ROW_SCOPE="keys"):
            assert rowscope.explain(Doc, USER, "read")["blocked"] == [reason]


@pytest.mark.contract("KEYS.fallback")
def test_wildcard_set_shape():
    # A wildcard and a suffix have no combined shorthand in the parser.
    # Exercise the allowed-subject representation at the policy boundary.
    from dataclasses import replace

    schema = parse_zed(policy(VIA, GROUP))
    doc = schema.get_definition(DOC)
    rel = replace(
        doc.relations[0], allowed_subjects=(AllowedSubject("spec/team", "member", wildcard=True),)
    )
    schema.definitions = tuple(
        replace(d, relations=(rel,)) if d is doc else d for d in schema.definitions
    )
    with security_world(schema):
        compare("subject-shape")


@pytest.mark.contract("KEYS.fallback")
@pytest.mark.parametrize(
    "actor",
    [SubjectRef.of("spec/team", "g", "member"), anonymous_actor(), SubjectRef.of("auth/user", "")],
)
def test_subject_shape(actor):
    with security_world(policy(VIA, GROUP)):
        if actor == anonymous_actor():
            with capture() as (counts, sent):
                assert list(rows(actor)) == []
            assert not sent and counts.no_scope == {(*READ, "root", "empty"): 1}
            compare("subject-shape", lambda: list(rows(actor).scoped()), origin="embedded")
            return
        compare("subject-shape", lambda: list(rows(actor)))


@pytest.mark.contract("KEYS.fallback")
def test_context_and_alias_are_render_choices():
    with security_world(DIRECT):
        expr = read.scope_expression(
            backend=backend(), actor=USER, action="read", model=Doc, using="default", origin="root"
        )
        expr.operation = read._Operation.begin(backend(), USER, "default", context={})
        compare("caveat", lambda: list(Doc._base_manager.filter(expr)))
        # Change just routing for the relationship manager, keeping this
        # statement and the control on default, including a hit on each path.
        with capture() as (counts, _):
            list(rows())
            with route_to("elsewhere"):
                list(rows().using("default"))
                list(rows().using("default"))
            list(rows())
        assert counts.dispatched == {
            (*READ, "root", "lowered"): 2,
            (*READ, "root", "compiled:alias"): 2,
        }
        assert counts.statements["builds"] == counts.statements["hits"] == 2


@pytest.mark.contract("KEYS.fallback", "ROUTE.one-alias-per-statement")
@pytest.mark.second_database
@pytest.mark.django_db(transaction=True, databases=["default", "second"])
def test_actual_second_database():
    with security_world(DIRECT, using="second"):
        with system_context(reason="second database"):
            Doc.objects.create(pk=1)
        write_relationships([RelationshipTuple(ObjectRef(DOC, "1"), "viewer", USER)])
        with route_to("default"):
            assert compare("alias", lambda: list(rows().using("second")), using="second") == [1]


@pytest.mark.contract("IDENT.id-attr-scalar", "KEYS.fallback")
def test_integer_primary_key(monkeypatch):
    link = TreeChild._meta.pk
    assert integer_primary_key(TreeNode, "pk") is TreeNode._meta.pk
    assert integer_primary_key(TreeChild, "pk") is link
    assert integer_primary_key(TreeChild, link.attname) is link
    assert integer_primary_key(TreeChild, link.name) is None
    assert integer_primary_key(TreeChild, "id") is None  # the inherited primary key
    assert integer_primary_key(TreeChild, "missing") is None
    assert integer_primary_key(FlagRow, "flag") is None

    with monkeypatch.context() as change:
        change.setattr(link, "primary_key", False)
        assert integer_primary_key(TreeChild, "pk") is None
    with monkeypatch.context() as change:
        change.setattr(link.remote_field, "parent_link", False)
        assert integer_primary_key(TreeChild, "pk") is None
        query = TreeChild._base_manager.filter(pk=1).query
        assert (
            read._known_identities(TreeChild, query.resolve_ref("pk"), query.where, "default")
            is None
        )


@pytest.mark.contract("COST.bounded-pk-read", "KEYS.fallback")
@pytest.mark.parametrize(("model", "attr"), [(FlagRow, "flag"), (FolderProfile, "folder_id")])
def test_unique_integer_identity_bounds_only_the_compiled_read(monkeypatch, model, attr):
    monkeypatch.setattr(model._meta, "rebac_id_attr", attr, raising=False)
    kind = model._meta.rebac_resource_type
    with security_world(DIRECT.replace(DOC, kind)), override_settings(REBAC_ROW_SCOPE="keys"):
        query = model._base_manager.filter(**{attr: 1}).query
        assert read._known_identities(model, query.resolve_ref(attr), query.where, "default") == (
            1,
        )
        assert rowscope.explain(model, USER, "read")["blocked"] == ["backing"]
        compare("backing", lambda: list(rows(model=model)), key=(kind, "read"))


@pytest.mark.contract("KEYS.equal-rows", "KEYS.structure", "SEM.field-forward")
@pytest.mark.parametrize("reach", [False, True], ids=["keys", "keys-reach"])
def test_child_reads_through_its_primary_parent_link(settings, reach):
    settings.REBAC_CONSTANT_ARM_REACH = reach
    settings.REBAC_EVEN_EXCLUSION_FACTS = reach
    settings.REBAC_CHECK_ROW_SCOPE = reach
    with security_world("""
        definition auth/user {}
        definition tree/node {
            relation viewer: auth/user
            permission read = viewer
        }
        definition tree/child {
            relation node: tree/node // rebac:field=treenode_ptr
            permission read = node->read
        }
    """):
        with system_context(reason="two children and a parent without a child"):
            TreeChild.objects.create(id=1)
            TreeChild.objects.create(id=2)
            TreeNode.objects.create(pk=3)
        write_relationships(
            [RelationshipTuple(ObjectRef("tree/node", str(pk)), "viewer", USER) for pk in (1, 3)]
        )

        def select():
            return (
                list(rows(model=TreeChild)),
                backend().held(
                    subject=USER, resource_type="tree/child", action="read", ids=["1", "2"]
                ),
                list(rows(model=TreeChild).scoped()),
            )

        with capture(False), evaluator_scope():
            control = select()
        with capture() as (counts, _), evaluator_scope():
            plan = rowscope.explain(TreeChild, USER, "read")
            assert plan["applies"] and not plan["obstacles"]
            assert select() == control == ([1], {"1"}, [1])
        assert counts.dispatched == {
            ("tree/child", "read", origin, "lowered"): 1
            for origin in ("root", "candidates", "embedded")
        }


@pytest.mark.contract("KEYS.fallback")
def test_other_key_and_backing_shapes(monkeypatch):
    with security_world(DIRECT.replace("spec/doc", "spec/codedfolder")):
        monkeypatch.setattr(CodedFolder._meta, "rebac_id_attr", "code", raising=False)
        compare("backing", lambda: list(rows(model=CodedFolder)), key=("spec/codedfolder", "read"))
    with security_world("""
        definition auth/user {}
        definition spec/folder { relation viewer: auth/user }
        definition spec/looseref {
            relation folder: spec/folder // rebac:field=folder
            permission read = folder->viewer
        }
    """):
        compare("backing", lambda: list(rows(model=LooseRef)), key=("spec/looseref", "read"))
    with security_world("""
        definition auth/user {}
        definition tree/node {
            relation viewer: auth/user
            relation lineage: tree/node // rebac:lineage={"path":"path","parent":"parent","scope":["space","zone"],"width":6}
            permission read = lineage->viewer
        }
    """):
        compare("backing", lambda: list(rows(model=TreeNode)), key=("tree/node", "read"))


@pytest.mark.contract("KEYS.fallback")
@pytest.mark.parametrize(
    ("model", "target", "path"),
    [
        (CodedFolder, "spec/codedfolder", "parent"),
    ],
    ids=["non-identity"],
)
def test_unsupported_key_paths(model, target, path):
    source = model._meta.rebac_resource_type
    viewer = "relation viewer: auth/user"
    text = f"""
    definition auth/user {{}}
    {f"definition {target} {{ {viewer} }}" if target != source else ""}
    definition {source} {{
        {viewer if target == source else ""}
        relation link: {target} // rebac:field={path}
        permission read = link->viewer
    }}
    """
    with security_world(text):
        compare("backing", lambda: list(rows(model=model)), key=(source, "read"))


@pytest.mark.contract("KEYS.fallback", "ROUTE.one-alias-per-statement")
def test_target_routed_to_another_database():
    class Elsewhere:
        def db_for_read(self, model, **hints):
            return "elsewhere" if model is Folder else "default"

    with materialize(path_world()), override_settings(DATABASE_ROUTERS=[Elsewhere()]):
        assert compare("alias") == [1, 2, 4]


@pytest.mark.contract("KEYS.fallback", "KEYS.row-flag")
@pytest.mark.parametrize(
    ("kind", "expression", "reason", "expected"),
    [
        (SchemaOverride.KIND_EXTEND, "editor", "override", [1]),
        (SchemaOverride.KIND_DISABLE, "blocked->row_flag", "exclusion", []),
    ],
)
def test_live_override(tmp_path, monkeypatch, kind, expression, reason, expected):
    text = policy("""
        relation viewer: auth/user
        relation editor: auth/user
        relation blocked: spec/doc // rebac:const={"target_id":"hidden","filters":{"label":"doc-1"}}
        permission row_flag = authenticated
        permission read = viewer
    """)
    if kind == SchemaOverride.KIND_DISABLE:
        text = text.replace("read = viewer", "read = editor")
    scenario = world(text, [edge("spec/doc:1#editor@auth/user:1")], [Row(DOC, "1")])
    source = tmp_path / "permissions.zed"
    source.write_text(scenario.zed)
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    with materialize(scenario):
        call_command("rebac", "sync", stdout=StringIO(), stderr=StringIO())
        reset_backend()
        target = SchemaPermission.objects.get(definition__resource_type=DOC, name="read")
        SchemaOverride.objects.create(
            kind=kind,
            target=target,
            expression=expression,
            reason="stored preflight",
        )
        # Prepare the policy once. Schema publication checks have their own
        # caching contract, separate from the scoped data statement.
        prepared = rows().scoped()
        assert compare(reason, lambda: list(prepared.all()), origin="embedded") == expected


@pytest.mark.contract("KEYS.fallback")
def test_policy_does_not_use_the_fallback_compiler():
    with security_world(POLICIES["unused-target"][1]):
        op = read._Operation.begin(backend(), USER, "default")
        compiler = op.compiler(op.verdicts(READ))
        before = {
            name: dict(value) for name, value in vars(compiler).items() if isinstance(value, dict)
        }
        with patch.object(rowscope, "_policy_plan", wraps=rowscope._policy_plan) as decide:
            plan = op.policy.row_plan(READ)
            assert plan.codes == ("exclusion",)
            assert op.policy.row_plan(READ) is plan
            decide.assert_called_once_with(op.policy.program, READ)
        assert all(getattr(compiler, name) == value for name, value in before.items())
        assert not compiler._id_sets


@pytest.mark.contract("KEYS.fallback")
@pytest.mark.parametrize("path", ["does_not_exist", "folder__does_not_exist"])
def test_compiler_error_is_unchanged(path):
    text = policy(
        f"""
        relation link: spec/folder // rebac:field={path}
        permission read = link->viewer
    """,
        "definition spec/folder { relation viewer: auth/user }",
    )
    with security_world(text):
        errors = []
        for mode in (False, "keys"):
            with capture(mode), pytest.raises(SchemaError, match=r"rebac\.E009") as exc:
                list(rows())
            errors.append(str(exc.value))
        assert errors[0] == errors[1]


@pytest.mark.contract("KEYS.pinned-choices", "KEYS.grants-in-statement")
def test_inherited_selection_rechecks_witness_without_reopening_sibling(settings):
    settings.REBAC_ACTOR_PROFILES = False
    text = policy(
        """
        relation folder: spec/folder // rebac:field=folder
        permission read = folder->read
    """,
        """
        definition spec/role { relation member: auth/user }
        definition spec/folder {
            relation viewer: auth/user
            relation admin: spec/role // rebac:const=admin
            permission read = (admin->member + viewer)
        }
    """,
    )
    with security_world(text):
        with system_context(reason="inherited witness"):
            Folder.objects.create(pk=1)
            Doc.objects.create(pk=1, folder_id=1)
        grant = RelationshipTuple(ObjectRef("spec/role", "admin"), "member", USER)
        sibling = RelationshipTuple(ObjectRef("spec/folder", "1"), "viewer", USER)
        write_relationships([grant, sibling])
        with evaluator_scope():
            pinned = rows().scoped()
            assert list(pinned.all()) == [1]
            backend().delete_relationship(grant)
            # The witness covers the read in its own evaluator, which the
            # revocation reaches only from the next (CONS.covered-read-scope).
            with capture() as (counts, _):
                assert list(pinned.all()) == [1]
            assert counts.dispatched == {(*READ, "embedded", "covered"): 1}
            # Outside it the pinned positive choice rechecks the revoked
            # witness alone and never reopens the sibling grant.
            with evaluator_scope():
                with capture(False):
                    assert list(pinned.all()) == []
                with capture() as (counts, _):
                    assert list(pinned.all()) == list(pinned.all()) == []
                assert counts.dispatched == {(*READ, "embedded", "lowered"): 2}
                for entry in map(json.loads, counts.json_lines().splitlines()):
                    assert {"kind": "spec/folder#read", "label": "kept:witness"} in entry["arms"]
                    assert all(arm["kind"] != "spec/folder#viewer" for arm in entry["arms"])
                # A new unit can select the sibling.
                assert list(rows()) == [1]


@pytest.mark.contract("KEYS.pinned-choices", "KEYS.false-root")
def test_pinned_reach_answer_without_an_inherited_selection(settings):
    settings.REBAC_CONSTANT_ARM_REACH = True
    settings.REBAC_ACTOR_PROFILES = False
    text = policy(
        """
        relation viewer: auth/user
        relation admin: spec/role // rebac:const=admin
        permission read = (viewer & admin->member)
    """,
        "definition spec/role { relation member: auth/user }",
    )
    with security_world(text), evaluator_scope():
        expr = read.scope_expression(
            backend=backend(), actor=USER, action="read", model=Doc, using="default", origin="root"
        )
        assert not expr.inherited and expr.answers == {("spec/role", "member", "admin"): False}
        with capture(False):
            assert list(Doc._base_manager.filter(expr)) == []
        with capture() as (counts, sent):
            assert list(Doc._base_manager.filter(expr)) == []
        assert not sent and not counts.dispatched
        assert counts.no_scope == {(*READ, "root", "empty"): 1}


def wide(n, form="grouped"):
    # Each alias retains its own lookup. Direct peers of the same shape
    # would now share a single subselect regardless of the width.
    relations = [f"reader_{i}" for i in range(n)]
    # Keep the grouped structural boundary independent of SQLite's two
    # expression limits. Aliases of unions flatten again in the keys form.
    aliases = [f"use_{name}" for name in relations]
    first, second = aliases[::2], aliases[1::2]
    if form == "mixed":
        first, second = aliases[:-2], aliases[-2:]
    join = " & " if form == "and" else " + "
    read = "(first + second)" if form == "aliases" else "(first & second)"
    first_group = join.join(first)
    # Keep repr(schema) within Python's recursion limit. Parentheses within
    # one union introduce no alias. Both builders flatten all its operands.
    if form == "or":
        read = f"(({first_group}) + ({join.join(second)}))"
    if form == "mixed":
        first_group = f"(({join.join(first[::2])}) + ({join.join(first[1::2])}))"
    return policy(
        "\n".join(
            [
                *(f"relation {name}: auth/user" for name in relations),
                *(f"permission use_{name} = {name}" for name in relations),
                "permission first = " + first_group,
                "permission second = " + join.join(second),
                "permission read = " + read,
            ]
        )
    )


def generic_deep(n):
    return policy(
        "relation link: spec/doc // rebac:field=generic_parent\n"
        "permission read = link->step1\n"
        + "".join(f"permission step{i} = link->step{i + 1}\n" for i in range(1, n))
        + f"permission step{n} = authenticated"
    )


def deep(n):
    # n - 1 distinct stored arrows followed by one direct grant.
    return policy(
        "relation link: chain/node1\npermission read = link->read",
        *(
            f"definition chain/node{i} {{ relation link: chain/node{i + 1} permission read = link->read }}"
            for i in range(1, n - 1)
        ),
        f"definition chain/node{n - 1} {{ relation viewer: auth/user permission read = viewer }}",
    )


@pytest.mark.contract("KEYS.fallback", "KEYS.structure")
def test_correlated_limits_are_independent():
    assert (rowscope._SUBQUERIES, rowscope._NESTING) == (24, 8)
    limits = rowscope._Keys.limits("default")
    assert (limits.selects, limits.depth) == (
        (24, 8) if connection.vendor == "mysql" else (512, 16)
    )
    for count in (24, 25):
        with security_world(wide(count)), override_settings(REBAC_ROW_SCOPE=True):
            plan = rowscope.explain(Doc, USER, "read")
            assert plan["subqueries"] == count
            assert plan["applies"] == (count == 24)
            assert (rowscope.row_conditions(Doc, USER, "read", "default") is not None) == (
                count == 24
            )


@pytest.mark.contract("KEYS.fallback", "KEYS.structure")
def test_mysql_keys_limits():
    limits = rowscope._KEY_LIMITS["mysql"]
    assert (limits.selects, limits.depth) == (24, 8)


@pytest.mark.contract("KEYS.fallback", "KEYS.size-record")
def test_unmeasured_keys_limits(monkeypatch):
    from sys import maxsize

    from django.db import connections

    monkeypatch.setattr(connections["default"], "vendor", "unmeasured")
    limits = rowscope._Keys.limits("default")
    assert (limits.selects, limits.depth) == (24, 8)
    assert limits.height == limits.compound_terms == maxsize


@pytest.mark.contract("KEYS.fallback", "KEYS.structure")
@pytest.mark.parametrize("vendor", ["native", "mysql"])
@pytest.mark.parametrize("policy_factory", [wide, deep, generic_deep])
def test_expanded_limits(monkeypatch, vendor, policy_factory):
    if vendor == "mysql":
        # Exercise the smaller budgets with the native compiler and database.
        monkeypatch.setitem(rowscope._KEY_LIMITS, connection.vendor, rowscope._KEY_LIMITS["mysql"])
    limits = rowscope._Keys.limits("default")
    maximum = limits.selects if policy_factory is wide else limits.depth
    with security_world(policy_factory(maximum)):
        with capture(False):
            expected = list(rows())
        with capture() as (counts, _):
            assert list(rows()) == expected
        outcome = "lowered:unanchored" if policy_factory is generic_deep else "lowered"
        assert counts.dispatched == {(*READ, "root", outcome): 1}
    with (
        security_world(policy_factory(maximum + 1)),
        patch.object(rowscope._Keys, "emit", side_effect=AssertionError("oversize emitted")),
    ):
        compare("size")


@pytest.mark.contract("KEYS.fallback", "KEYS.structure")
def test_diamond_counts_each_inline_occurrence(monkeypatch):
    with materialize(stored_world()):

        def run():
            return list(rows(action="shared"))

        # Both links need the shared target. Four expanded lookups, three distinct.
        limits = rowscope._KEY_LIMITS[connection.vendor]
        monkeypatch.setitem(rowscope._KEY_LIMITS, connection.vendor, limits._replace(selects=4))
        with capture() as (counts, _):
            assert run() == [3, 4]
        assert counts.dispatched == {(DOC, "shared", "root", "lowered"): 1}
        monkeypatch.setitem(rowscope._KEY_LIMITS, connection.vendor, limits._replace(selects=3))
        with patch.object(rowscope._Keys, "emit", side_effect=AssertionError("oversize emitted")):
            compare("size", run, key=(DOC, "shared"))


@pytest.mark.contract("KEYS.fallback", "KEYS.structure", "KEYS.size-record")
def test_actual_binds_including_padded_slots(monkeypatch):
    assert rowscope._BINDS == 32_766
    with materialize(stored_world()):

        def run():
            return list(rows(action="direct").filter(pk__in=[1, 2, 3]))

        with capture() as (counts, sent):
            assert run() == [1]
        key = (DOC, "direct")
        assert counts.dispatched == {(*key, "root", "lowered"): 1}
        # The three outer query literals aren't part of the scope. Inside
        # the scope these three ids use four slots, including the spare.
        scope_binds = json.loads(counts.json_lines())["size"]["description"]["binds"]
        assert scope_binds == sent[-1][1] - 3
        # A data descriptor overrides both SQLite's property and PostgreSQL's
        # cached value on the already open connection.
        limit = PropertyMock(return_value=scope_binds)
        monkeypatch.setattr(type(connection.features), "max_query_params", limit)
        with capture() as (counts, _):
            assert run() == [1]
        assert counts.dispatched == {(*key, "root", "lowered"): 1}
        assert counts.statements["hits"] == 1
        limit.return_value = scope_binds - 1
        with patch.object(rowscope._Keys, "emit", side_effect=AssertionError("oversize emitted")):
            assert compare("size", run, key=key) == [1]


@pytest.mark.contract("KEYS.fallback", "KEYS.structure")
@pytest.mark.parametrize(
    ("zed", "action"),
    [
        (DIRECT, "read"),
        (DIRECT_UNION, "read"),
        (PATHS, "two_keys"),
        (PATHS, "wire_then_key"),
        (PATHS, "filtered_fixed"),
        (generic_deep(2), "read"),
    ],
    ids=["direct", "union", "two-keys", "wire-then-key", "fixed", "generic"],
)
def test_bind_ceiling(monkeypatch, zed, action):
    with security_world(zed):
        operation = read._Operation.begin(backend(), USER, "default")
        at = read._model_at(Doc)
        # Exercise the real ceiling without executing a query past the
        # database limit. Model candidate slots are separately capped today.
        monkeypatch.setattr(type(connection.features), "max_query_params", None)
        with capture() as (_, sent):
            list(rows(action=action))
        remaining = 32_766 - sent[-1][1]
        for extra, outcome in ((0, ""), (1, "size")):
            with capture() as (_, sent):
                reason, plan = rowscope._preflight(
                    operation,
                    Doc,
                    (DOC, action),
                    at,
                    alias="default",
                    origin="root",
                    slots=remaining + extra,
                    reference=lambda: operation.compiler(operation.verdicts((DOC, action))),
                    candidate_probe=False,
                )
            assert not sent
            assert reason == outcome and (plan is None) == bool(outcome)


@pytest.mark.contract("KEYS.embedded-reference", "KEYS.equal-rows")
def test_embedded_negative_contexts():
    def run():
        inner = rows(action="via_role")
        outer = Doc._base_manager.order_by("pk").values_list("pk", flat=True)
        return (
            list(outer.exclude(pk__in=inner)),
            list(outer.filter(~Exists(inner.filter(pk=OuterRef("pk"))))),
            list(
                outer.annotate(
                    total=Count("pk", filter=Exists(inner.filter(pk=OuterRef("pk"))))
                ).filter(total=0)
            ),
            list(outer.exclude(pk__in=inner[:1])),
            sorted(outer.order_by().difference(inner.order_by())),
        )

    with materialize(stored_world()), evaluator_scope():
        with capture(False):
            control = run()
        with capture() as (counts, _):
            assert run() == control == ([1, 2, 4],) * 5
        # The filtered aggregate appears in SELECT and HAVING.
        assert counts.dispatched == {(DOC, "via_role", "embedded", "lowered"): 6}
