"""A scope can select an arm early. Only its live predicate can admit a row."""

import json
import os
import subprocess
import sys
from collections import Counter
from unittest.mock import patch

import pytest
from django.db import connection

from rebac import (
    ObjectRef,
    RelationshipTuple,
    backend,
    evaluator_scope,
    rowscope,
    write_relationships,
)
from rebac.compile import read
from spec.app.models import Doc
from spec.row_keys import DOC, IDS, OTHER, USER, capture, compare, rows, sweep
from spec.row_keys import compiled_candidates as compiled_candidates
from spec.scenarios.data import Row
from spec.scenarios.library import materialize
from spec.scenarios.review import edge, subject, world
from spec.surfaces.spicedb import SpiceDB

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.contract("KEYS.pinned-choices", "KEYS.grants-in-statement"),
]

FOLDER = "spec/folder"
ROLE = ObjectRef("spec/role", "admin")
QUESTION = ("spec/role", "member", "admin")
POLICY = """
definition auth/user {}
definition spec/role {
    relation member: auth/user
}
definition spec/folder {
    relation viewer: auth/user
    relation admin: spec/role // rebac:const=admin
    permission read = (admin->member + viewer)
    permission elevated = admin->member
    permission aliased = (viewer + elevated)
}
definition spec/doc {
    relation folder: spec/folder // rebac:field=folder
    relation marked: spec/folder // rebac:field={"path":"folder","filters":{"label":"doc-1"}}
    relation linked: spec/folder
    relation alternate: spec/folder
    relation permit: auth/user:*
    permission read = folder->read
    permission filtered = marked->read
    permission selected = (folder->read & permit)
    permission aliased = (folder->aliased & permit)
    permission single = linked->read
    permission shared = (linked->read + alternate->read)
}
"""
SCENARIO = world(
    POLICY,
    [
        edge("spec/role:admin#member@auth/user:1"),
        edge("spec/folder:1#viewer@auth/user:1"),
        edge("spec/folder:2#viewer@auth/user:2"),
        edge("spec/doc:1#linked@spec/folder:1"),
        edge("spec/doc:2#linked@spec/folder:2"),
        edge("spec/doc:4#alternate@spec/folder:2"),
        *(edge(f"spec/doc:{i}#permit@auth/user:*") for i in IDS),
    ],
    [
        Row(FOLDER, "1"),
        Row(FOLDER, "2"),
        Row(DOC, "1", folder="1"),
        Row(DOC, "2", folder="2"),
        Row(DOC, "3", folder="1"),
        Row(DOC, "4"),
    ],
    projected=[
        edge("spec/folder:1#admin@spec/role:admin"),
        edge("spec/folder:2#admin@spec/role:admin"),
        edge("spec/doc:1#folder@spec/folder:1"),
        edge("spec/doc:2#folder@spec/folder:2"),
        edge("spec/doc:3#folder@spec/folder:1"),
        edge("spec/doc:1#marked@spec/folder:1"),
    ],
)


@pytest.fixture
def choices(settings, compiled_candidates):
    settings.REBAC_ACTOR_PROFILES = False
    settings.REBAC_CONSTANT_ARM_REACH = True
    settings.REBAC_EVEN_EXCLUSION_FACTS = True
    settings.REBAC_CHECK_ROW_SCOPE = True
    with materialize(SCENARIO), evaluator_scope():
        yield


def prepare(actor, action):
    return read.scope_expression(
        backend=backend(), model=Doc, action=action, actor=actor, using="default", origin="root"
    )


@pytest.mark.contract("KEYS.equal-rows", "SEM.const-unfiltered", "SEM.field-null", "SEM.union")
@pytest.mark.spicedb
def test_choices_cold_and_warm(choices, oracle_channel, settings):
    settings.REBAC_ACTOR_PROFILES = True
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(SCENARIO)
    for action in ("read", "filtered", "selected", "aliased", "single", "shared"):
        for actor in (USER, OTHER, USER, OTHER):
            held = {i for i in IDS if oracle.check(subject(str(actor)), action, DOC, i)}
            ids = set(map(int, held))
            with capture(False):
                expected = sweep(actor, action, ids=IDS)
            with capture() as (counts, _):
                assert sweep(actor, action, ids=IDS) == expected
            assert expected == (Counter(ids), ids, len(ids), bool(ids), held, held)
            assert counts.dispatched == {
                (DOC, action, "root", "lowered"): 4,
                (DOC, action, "candidates", "lowered"): 2,
            }


@pytest.mark.parametrize("action", ["selected", "aliased", "single"])
def test_pinned_yes_selects_one_arm(choices, action):
    # An intersection or a stored link stops inherited witness discovery.
    # The parent union therefore has to select through the reach answer.
    expr = prepare(USER, action)
    assert not expr.inherited and expr.answers == {QUESTION: True}
    prepared = Doc._base_manager.filter(expr)
    backend().delete_relationship(RelationshipTuple(ROLE, "member", USER))
    with capture(False):
        assert list(prepared.all()) == []
    with capture() as (counts, _):
        assert list(prepared.all()) == []
    assert counts.dispatched == {(DOC, action, "root", "lowered"): 1}
    arms = json.loads(counts.json_lines())["arms"]
    assert {"kind": "spec/folder#admin->member", "label": "kept:witness"} in arms
    assert all(arm["kind"] != "spec/folder#viewer" for arm in arms)
    with evaluator_scope():
        assert 1 in rows(USER, action)


def test_pinned_no_folds_only_that_arrow(choices):
    expr = prepare(OTHER, "selected")
    assert not expr.inherited and expr.answers == {QUESTION: False}
    prepared = Doc._base_manager.filter(expr).values_list("pk", flat=True)
    write_relationships([RelationshipTuple(ROLE, "member", OTHER)])
    with capture(False):
        assert list(prepared.all()) == [2]
    with capture() as (counts, _):
        assert list(prepared.all()) == [2]
    assert counts.dispatched == {(DOC, "selected", "root", "lowered"): 1}
    arms = {arm["kind"] for arm in json.loads(counts.json_lines())["arms"]}
    assert "spec/folder#viewer" in arms and "spec/folder#admin->member" not in arms
    with evaluator_scope():
        assert list(rows(OTHER, "selected")) == [1, 2, 3]


def test_disabled_reach_asks_nothing(choices, settings):
    settings.REBAC_CONSTANT_ARM_REACH = False
    with (
        patch.object(read, "_constant_target_statement", side_effect=AssertionError("reach probe")),
        capture() as (_, statements),
    ):
        expr = prepare(USER, "selected")
        assert not expr.inherited and not expr.answers
        assert not statements


@pytest.mark.parametrize("actor,allowed", [(USER, True), (OTHER, False)])
def test_candidates_keep_their_choices(choices, actor, allowed):
    assert prepare(actor, "selected").answers == {QUESTION: allowed}

    def run():
        checked = backend().check_access(
            subject=actor, resource=ObjectRef(DOC, "1"), action="selected"
        )
        held = backend().held(subject=actor, action="selected", resource_type=DOC, ids=IDS)
        return checked.allowed, held

    with capture(False):
        expected = run()
    with capture() as (counts, _):
        assert run() == expected == (allowed, {"1", "2", "3"} if allowed else {"2"})
    assert counts.dispatched == {(DOC, "selected", "candidates", "lowered"): 2}
    for line in counts.json_lines().splitlines():
        arms = {arm["kind"] for arm in json.loads(line)["arms"]}
        assert ("spec/folder#admin->member" in arms) is allowed
        assert ("spec/folder#viewer" in arms) is not allowed


def test_selection_path_is_empty_on_lowerable_unions(settings):
    # The benchmark stand-ins have their own Django project.
    subprocess.run(
        [sys.executable, "-m", "spec.test_row_keys_shapes", "choices", settings.SPEC_LAYOUT],
        env={**os.environ, "PYTHONHASHSEED": "0"},
        check=True,
    )


@pytest.mark.contract("KEYS.structure")
@pytest.mark.parametrize("actor", [USER, OTHER])
@pytest.mark.parametrize("action", ["read", "filtered", "selected", "aliased", "single", "shared"])
def test_choices_not_larger_than_compiled(choices, actor, action):
    expr = prepare(actor, action)
    assert expr.answers == {QUESTION: actor == USER}
    assert bool(expr.inherited) == (actor == USER and action in ("read", "filtered"))
    selection = Doc._base_manager.filter(expr).order_by("pk").values_list("pk", flat=True)
    with capture(False) as (_, reference):
        expected = list(selection.all())
    with capture() as (counts, actual):
        assert list(selection.all()) == expected
    assert counts.dispatched == {(DOC, action, "root", "lowered"): 1}
    [(original, original_binds)] = reference
    [(sql, binds)] = actual
    assert len(sql.encode()) <= len(original.encode())
    assert binds <= original_binds
    if actor == OTHER and connection.vendor == "postgresql":
        assert sql.count("(SELECT FALSE)") == original.count("(SELECT FALSE)") > 0


@pytest.mark.contract("KEYS.structure", "KEYS.fallback")
@pytest.mark.parametrize(
    "action, actor", [("read", USER), ("selected", USER), ("shared", OTHER), ("shared", USER)]
)
def test_choice_forms_are_counted_as_emitted(choices, action, actor, settings, monkeypatch):
    expr = prepare(actor, action)
    key = DOC, action

    def run():
        return list(Doc._base_manager.filter(expr).order_by("pk").values_list("pk", flat=True))

    with capture() as (counts, sent):
        expected = run()
    assert counts.dispatched == {(*key, "root", "lowered"): 1}
    [(sql, binds)] = sent
    postgres = connection.vendor == "postgresql"
    registry = settings.SPEC_LAYOUT == "registry"
    if action == "shared":
        # Charge both branches, including a full copy of each named lookup.
        if actor == OTHER or postgres:
            assert sql.count("rebac_ids_") >= 3
        single = prepare(actor, "single")
        with capture() as (_, one):
            list(Doc._base_manager.filter(single))
        binds = 2 * one[-1][1] - (4 + int(not connection.features.has_native_boolean_field))
        if actor == OTHER:
            selects, depth = 4 + 2 * int(postgres), 2
        else:
            # PostgreSQL references the witness through a named singleton.
            binds += 2 * int(postgres)
            selects = 2 * (2 + int(postgres) + int(registry) * (4 if postgres else 1))
            depth = 2 + int(postgres) + int(registry)
    else:
        # Registry points select the resource identity. PostgreSQL also
        # projects the three subject comparisons through scalar probes.
        selects = 1 + int(registry) * (4 if postgres else 1) + int(action == "selected")
        depth = 1 + int(registry)

    for limit, exact in (("_SUBQUERIES", selects), ("_NESTING", depth), ("_BINDS", binds)):
        with monkeypatch.context() as patcher:
            patcher.setattr(rowscope, limit, exact)
            with capture() as (counts, _):
                assert run() == expected
            assert counts.dispatched == {(*key, "root", "lowered"): 1}
            patcher.setattr(rowscope, limit, exact - 1)
            with patch.object(
                rowscope._Keys, "emit", side_effect=AssertionError("oversize emitted")
            ):
                assert compare("size", run, key=key) == expected
