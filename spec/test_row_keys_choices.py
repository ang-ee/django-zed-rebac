"""A scope can select an arm early. Only its live predicate can admit a row."""

import json
import os
import re
import subprocess
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest
from django.apps import apps
from django.db import connection, transaction
from django.db.migrations.state import ProjectState
from django.db.models import Count, Exists, F, OuterRef, Q, Sum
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
    write_relationships,
)
from rebac.compile import ctes, read
from rebac.models import active_relationship_model
from spec.app.models import Doc, Folder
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
    relation banned: auth/user
    permission read = folder->read
    permission filtered = marked->read
    permission selected = (folder->read & permit)
    permission blocked = (selected - banned)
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
    expr = read.scope_expression(
        backend=backend(), model=Doc, action=action, actor=actor, using="default", origin="root"
    )
    # These tests exercise the lowering beneath the pinned choices, which a
    # covering witness (CONS.covered-read-scope) would replace by the fence.
    expr.covering = None
    return expr


@pytest.mark.contract(
    "KEYS.equal-rows",
    "SEM.const-unfiltered",
    "SEM.field-null",
    "SEM.union",
    "CONS.covered-read-scope",
)
@pytest.mark.spicedb
def test_choices_cold_and_warm(choices, oracle_channel, settings):
    settings.REBAC_ACTOR_PROFILES = True
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(SCENARIO)
    for action in ("read", "filtered", "selected", "aliased", "single", "shared"):
        for actor in (USER, OTHER, USER, OTHER):
            # The admin's constant arm covers folder->read: every doc, also
            # doc 4 without a folder, which the oracle leaves out. Only the
            # read action is covered, and a filtered arrow never covers.
            covered = actor == USER and action == "read"
            held = (
                set(IDS)
                if covered
                else {i for i in IDS if oracle.check(subject(str(actor)), action, DOC, i)}
            )
            ids = set(map(int, held))
            with capture(False):
                expected = sweep(actor, action, ids=IDS)
            with capture() as (counts, _):
                assert sweep(actor, action, ids=IDS) == expected
            assert expected == (Counter(ids), ids, len(ids), bool(ids), held, held)
            outcome = "covered" if covered else "lowered"
            assert counts.dispatched == {
                (DOC, action, "root", outcome): 4,
                (DOC, action, "candidates", outcome): 2,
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


@pytest.mark.contract("KEYS.fallback")
@pytest.mark.parametrize("reason", ["exclusion", "alias", "size", "origin", "enumeration"])
def test_refusal_sends_only_the_compiled_read(choices, monkeypatch, reason):
    class Elsewhere:
        def db_for_read(self, model, **hints):
            return "elsewhere" if model is Folder else "default"

    action = "blocked" if reason == "exclusion" else "selected"

    def run():
        if reason == "enumeration":
            ids = backend().accessible(subject=USER, resource_type=DOC, action=action)
            return sorted(map(int, ids))
        if reason == "origin":
            predicate = backend().permission_expression(
                model=Doc, subject=USER, action=action, using="default", identity=F("pk")
            )
            return list(
                Doc._base_manager.filter(predicate).order_by("pk").values_list("pk", flat=True)
            )
        return list(rows(USER, action))

    with (
        override_settings(DATABASE_ROUTERS=[Elsewhere()] if reason == "alias" else []),
        monkeypatch.context() as patcher,
    ):
        if reason == "size":
            limits = rowscope._KEY_LIMITS[connection.vendor]
            patcher.setitem(rowscope._KEY_LIMITS, connection.vendor, limits._replace(selects=0))
        with evaluator_scope(), capture(False, parameters=True) as (_, original):
            assert run() == [1, 2, 3]
            assert run() == [1, 2, 3]
        # One probe, then two live reads. Enumeration also visits tuple-only ids.
        if reason != "enumeration":
            assert len(original) == 3
        with evaluator_scope(), capture(parameters=True) as (counts, sent):
            assert run() == [1, 2, 3]
            assert run() == [1, 2, 3]
            assert prepare(USER, "selected").answers == {QUESTION: True}
    if reason == "enumeration":
        reason = "origin"
    origin = "other" if reason == "origin" else "root"
    assert counts.dispatched == {(DOC, action, origin, "compiled:" + reason): 2}
    assert not counts.facts
    for (sql, params), (text, values) in zip(sent, original, strict=True):
        assert sql == text
        assert ctes._same_params(params, values)


@pytest.mark.contract("KEYS.fallback")
@pytest.mark.parametrize("action", ["blocked", "selected"])
def test_ineligible_candidates_keep_reach_and_skip_point_attempt(choices, monkeypatch, action):
    reason = "exclusion" if action == "blocked" else "size"
    if reason == "size":
        limits = rowscope._KEY_LIMITS[connection.vendor]
        monkeypatch.setitem(rowscope._KEY_LIMITS, connection.vendor, limits._replace(selects=0))

    def run():
        held = backend().held(subject=USER, action=action, resource_type=DOC, ids=IDS)
        # read also has an inherited witness. A size refusal must precede
        # that optional batch when the caller just needs a point answer.
        point = "read" if reason == "size" else action
        checked = backend().check_access(subject=USER, action=point, resource=ObjectRef(DOC, "1"))
        return held, checked.allowed

    with (
        evaluator_scope(),
        override_settings(REBAC_CHECK_ROW_SCOPE=False),
        capture(False, parameters=True) as (_, original),
    ):
        assert run() == ({"1", "2", "3"}, True)
    with evaluator_scope(), capture(parameters=True) as (counts, sent):
        assert run() == ({"1", "2", "3"}, True)
    assert counts.dispatched == {(DOC, action, "candidates", "compiled:" + reason): 1}
    assert not counts.facts and len(sent) == 3
    for (sql, params), (text, values) in zip(sent, original, strict=True):
        assert sql == text
        assert ctes._same_params(params, values)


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
        assert sql.count("rebac_ids_") >= 3
        single = prepare(actor, "single")
        with capture() as (_, one):
            list(Doc._base_manager.filter(single))
        binds = 2 * one[-1][1] - (4 + int(not connection.features.has_native_boolean_field))
        if actor == OTHER:
            selects, depth = 4 + 2 * int(postgres), 2
        else:
            # Each reference to the named singleton adds an EXISTS projection.
            binds += 2
            selects = 2 * (3 + int(registry) * (4 if postgres else 1))
            depth = 3 + int(registry)
    else:
        # Registry points select the resource identity. PostgreSQL also
        # projects the three subject comparisons through scalar probes.
        selects = 1 + int(registry) * (4 if postgres else 1) + int(action == "selected")
        depth = 1 + int(registry)

    limits = rowscope._KEY_LIMITS[connection.vendor]
    for limit, exact in (("selects", selects), ("depth", depth), ("binds", binds)):
        with monkeypatch.context() as patcher:
            patcher.setitem(
                rowscope._KEY_LIMITS, connection.vendor, limits._replace(**{limit: exact})
            )
            with capture() as (counts, _):
                assert run() == expected
            assert counts.dispatched == {(*key, "root", "lowered"): 1}
            patcher.setitem(
                rowscope._KEY_LIMITS, connection.vendor, limits._replace(**{limit: exact - 1})
            )
            with patch.object(
                rowscope._Keys, "emit", side_effect=AssertionError("oversize emitted")
            ):
                assert compare("size", run, key=key) == expected


KINDS = """
definition auth/user {}
definition spec/team {
    relation viewer: auth/user
}
definition spec/folder {
    relation viewer: auth/user
    relation hidden: auth/user
    permission visible = (viewer - hidden)
}
definition spec/doc {
    relation viewer: auth/user
    relation linked: spec/team
    relation folder: spec/folder // rebac:field=folder
    relation fixed: spec/folder // rebac:const={"target_id":"2","filters":{"label":"doc-4"}}
    permission direct = viewer
    permission pair = (viewer + folder->viewer)
    permission remote = (folder->viewer + linked->viewer)
    permission read = (viewer + remote)
    permission inspected = (pair + fixed->viewer)
    permission delegated = (inspected + folder->visible)
    permission blocked = (viewer - folder->viewer)
}
"""
TEAM = "spec/team"
FIRST = RelationshipTuple(ObjectRef(FOLDER, "2"), "viewer", USER)
# Each reader passes the direct bound on a single type, regardless of sample order.
KIND_WORLD = world(
    KINDS,
    [
        edge("spec/doc:1#viewer@auth/user:1"),
        edge("spec/doc:10#viewer@auth/user:1"),
        edge("spec/folder:2#viewer@auth/user:2"),
        edge("spec/folder:10#viewer@auth/user:2"),
        edge("spec/doc:3#linked@spec/team:3"),
    ],
    [Row(FOLDER, "2"), *(Row(DOC, i, folder="2" if i == "2" else None) for i in IDS)],
    projected=[
        edge("spec/doc:2#folder@spec/folder:2"),
        edge("spec/doc:4#fixed@spec/folder:2"),
    ],
)
EXACT = pytest.mark.contract("KEYS.exact-kinds", "KEYS.equal-rows", "KEYS.structure")


@pytest.fixture
def past_bound(settings, compiled_candidates, monkeypatch):
    settings.REBAC_ACTOR_PROFILES = True
    monkeypatch.setattr(read, "_PROFILE_ROWS", 1)
    with materialize(KIND_WORLD), evaluator_scope():
        yield


def events(counts):
    return [
        event for line in counts.json_lines().splitlines() if "arms" in (event := json.loads(line))
    ]


@EXACT
@pytest.mark.spicedb
def test_exact_kinds_past_the_bound(past_bound, oracle_channel):
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(KIND_WORLD)
    for index, actor in enumerate((USER, OTHER, USER, OTHER)):
        held = {i for i in IDS if oracle.check(subject(str(actor)), "read", DOC, i)}
        ids = set(map(int, held))
        with capture(False) as (reference, original):
            expected = sweep(actor, "read", ids=IDS)
        assert not reference.facts
        with capture() as (counts, statements):
            assert sweep(actor, "read", ids=IDS) == expected
        assert expected == (Counter(ids), ids, len(ids), bool(ids), held, held)
        assert counts.dispatched == {
            (DOC, "read", "root", "lowered"): 4,
            (DOC, "read", "candidates", "lowered"): 2,
        }
        if index < 2:
            assert list(counts.facts.values()) == [1, 1]
            assert statements[0][0].count("EXISTS") == 2
            statements = statements[1:]
        else:
            assert not counts.facts
        assert len(statements) == 6
        for (sql, binds), (compiled, baseline) in zip(statements, original[-6:], strict=True):
            assert len(sql.encode()) <= len(compiled.encode())
            assert binds <= baseline
        for event in events(counts):
            viewers = [arm for arm in event["arms"] if arm["kind"].endswith("#viewer")]
            kind = DOC if actor == USER else FOLDER
            assert viewers == [{"kind": f"{kind}#viewer", "label": "needed"}]


@EXACT
@pytest.mark.parametrize(
    "limit,sets,direct,through,groups,expected",
    [
        (4, 2, 4, 4, 2, "exact"),
        (4, 2, 5, 4, 2, "broad"),
        (4, 2, 4, 5, 2, "broad"),
        (4, 2, 5, 5, 3, "unknown"),
        (1000, 64, 1001, 1001, 64, "broad"),
        (1000, 64, 65, 1001, 65, "unknown"),
    ],
)
def test_exact_kinds_bounds(settings, monkeypatch, limit, sets, direct, through, groups, expected):
    settings.REBAC_ACTOR_PROFILES = True
    monkeypatch.setattr(read, "_PROFILE_ROWS", limit)
    monkeypatch.setattr(read, "_PROFILE_SETS", sets)
    scenario = world(
        """
        definition auth/user {}
        definition spec/group { relation member: auth/user }
        definition spec/noise { relation viewer: auth/user | spec/group#member }
        definition spec/doc {
            relation viewer: auth/user | spec/group#member
            permission read = viewer
        }
        """,
        [
            *(edge(f"spec/group:{i}#member@auth/user:1") for i in range(groups)),
            *(edge(f"spec/noise:{i}#viewer@auth/user:1") for i in range(direct - groups)),
            *(edge(f"spec/noise:{i}#viewer@spec/group:0#member") for i in range(through)),
        ],
        [Row(DOC, "1")],
    )
    with materialize(scenario), evaluator_scope():
        with capture(False):
            assert list(rows()) == []
        with capture() as (counts, statements):
            assert list(rows()) == []
        assert len(counts.facts) == int(expected == "broad")
        assert len(statements) == int(expected != "exact")
        if expected == "unknown":
            assert counts.dispatched == {(DOC, "read", "root", "lowered"): 1}
            [event] = events(counts)
            assert len(event["arms"]) == 2
            assert all(arm["label"] == "kept:unknown" for arm in event["arms"])
        else:
            assert not counts.dispatched
            assert counts.no_scope == {(DOC, "read", "root", "empty"): 1}


@EXACT
def test_same_relation_on_several_types(past_bound):
    # Three held pairs and a two-row sample guarantee a positive answer,
    # whichever two rows the backend happens to sample.
    write_relationships([FIRST, RelationshipTuple(ObjectRef(TEAM, "3"), "viewer", USER)])
    with capture(False):
        control = sweep(USER, "read", ids=IDS)
    with capture() as (counts, sent):
        assert sweep(USER, "read", ids=IDS) == control
    assert control[1] == {1, 2, 3}
    assert 1 <= len(counts.facts) <= 2
    assert sent[0][0].count("EXISTS") == len(counts.facts)
    for event in events(counts):
        assert {a["kind"] for a in event["arms"] if a["kind"].endswith("#viewer")} == {
            f"{kind}#viewer" for kind in (DOC, FOLDER, TEAM)
        }
        assert all(arm["label"] == "needed" for arm in event["arms"])


@EXACT
def test_one_kinds_probe_per_unit(past_bound):
    prepare(USER, "read")
    with (
        patch.object(read, "_profile_probes", wraps=read._profile_probes) as probe,
        capture() as (counts, _),
    ):
        assert list(rows(USER, "pair")) == [1]
        assert list(rows()) == [1]
        assert backend().held(subject=USER, resource_type=DOC, action="read", ids=IDS) == {"1"}
    assert [call.args[2] for call in probe.call_args_list] == [
        ((FOLDER, "viewer"),),
        ((TEAM, "viewer"),),
    ]
    assert len(counts.facts) == 2
    records = [json.loads(line) for line in counts.json_lines().splitlines() if '"fact"' in line]
    assert {(r["fact"], r["digest"]): r["count"] for r in records} == counts.facts
    for (kind, digest), count in counts.facts.items():
        assert kind == "kinds" and count == 1 and len(bytes.fromhex(digest)) == 32
    with pytest.raises(TypeError):
        counts.facts["kinds", "extra"] = 1


@EXACT
@pytest.mark.parametrize("profiles", [True, False])
def test_ineligible_or_unprofiled_asks_nothing(past_bound, settings, profiles):
    settings.REBAC_ACTOR_PROFILES = profiles
    with capture() as (counts, _):
        assert list(rows(USER, "blocked")) == [1]
        if not profiles:
            assert list(rows()) == [1]
    assert counts.dispatched[DOC, "blocked", "root", "compiled:exclusion"] == 1
    assert not counts.facts
    if not profiles:
        assert len([a for a in events(counts)[-1]["arms"] if a["label"] == "kept:unknown"]) == 3


def outside_grant():
    # Migrations have no runtime hooks. Reuse the physical foreign keys on
    # the registry layout, just as in the read consistency specification.
    write_relationships([FIRST])
    model = active_relationship_model()
    stored = model.objects.get(
        resource_type=FOLDER,
        resource_id="2",
        relation="viewer",
        subject_type="auth/user",
        subject_id="1",
    )
    historical = ProjectState.from_apps(apps).apps.get_model(
        model._meta.app_label, model._meta.model_name
    )
    values = {
        field.attname: getattr(stored, field.attname) for field in model._meta.concrete_fields
    }
    backend().delete_relationship(FIRST)
    return lambda: historical.objects.create(**values)


@EXACT
@pytest.mark.contract("KEYS.embedded-reference")
def test_embedded_keeps_the_reference_profile(past_bound):
    def run():
        inner = rows(USER, "remote")
        outer = Doc._base_manager.order_by("pk").values_list("pk", flat=True)
        witness = Exists(inner.filter(pk=OuterRef("pk")))
        return (
            list(outer.exclude(pk__in=inner)),
            list(outer.filter(~witness)),
            list(outer.annotate(total=Count("pk", filter=witness)).filter(total=0)),
            list(outer.exclude(pk__in=inner[:1])),
            sorted(outer.order_by().difference(inner.order_by())),
        )

    grant = outside_grant()
    with capture() as (root, _):
        assert list(rows()) == [1]
    assert len(root.facts) == 2
    for expected in ([1, 2, 3, 4], [1, 3, 4]):
        if len(expected) == 3:
            grant()
        with capture(False):
            control = run()
        with capture() as (counts, _):
            assert run() == control == (expected,) * 5
        assert not counts.facts
        assert counts.dispatched == {(DOC, "remote", "embedded", "lowered"): 6}
        for event in events(counts):
            assert {a["kind"] for a in event["arms"] if a["label"] == "kept:unknown"} == {
                f"{FOLDER}#viewer",
                f"{TEAM}#viewer",
            }


@EXACT
@pytest.mark.contract("KEYS.embedded-reference", "KEYS.origin")
@pytest.mark.parametrize("prepared", [False, True], ids=["queryset", "prepared"])
def test_evaluated_root_is_embedded_in_difference(past_bound, prepared):
    grant = outside_grant()
    outer = Doc._base_manager.order_by().values_list("pk", flat=True)
    inner = outer.filter(prepare(USER, "remote")) if prepared else rows(USER, "remote").order_by()
    with capture() as (cold, _):
        assert list(inner) == []
    assert not cold.dispatched
    assert cold.no_scope == {(DOC, "remote", "root", "empty"): 1}
    assert len(cold.facts) == 2
    grant()
    # Pass the evaluated queryset itself. Even an order_by() clone would
    # reset the decision and conceal a root reused under subtraction.
    with capture(False):
        control = sorted(outer.difference(inner))
    with capture() as (counts, _):
        assert sorted(outer.difference(inner)) == control == [1, 3, 4]
    assert counts.dispatched == {(DOC, "remote", "embedded", "lowered"): 1}
    assert not counts.facts


@EXACT
@pytest.mark.parametrize("separate", [False, True], ids=["historical", "postgres-read-committed"])
def test_exact_kinds_race(past_bound, separate, settings):
    settings.REBAC_CONSTANT_ARM_REACH = settings.REBAC_CHECK_ROW_SCOPE = True
    if separate and connection.vendor != "postgresql":
        pytest.skip("two connections under PostgreSQL READ COMMITTED")
    grant = outside_grant()

    def commit():
        try:
            grant()
        finally:
            connection.close()

    with transaction.atomic():
        with capture() as (cold, _):
            assert list(rows()) == [1]
        assert len(cold.facts) == 2
        if separate:
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(commit).result()
        else:
            grant()
        with capture(False):
            control = sweep(USER, "read", ids=IDS)
        with capture() as (warm, _):
            observed = sweep(USER, "read", ids=IDS)
            assert control[1] == {1, 2} and control[-2:] == ({"1", "2"},) * 2
            assert observed == (Counter([1]), {1}, 1, True, {"1"}, {"1"})
            # A pinned fixed target makes the check try the row scope. Its
            # candidate misses row 2, which the ordinary point decision grants.
            assert (
                backend()
                .check_access(subject=USER, resource=ObjectRef(DOC, "2"), action="inspected")
                .allowed
            )
            assert warm.dispatched[DOC, "inspected", "candidates", "lowered"] == 1
        assert not warm.facts
    with evaluator_scope(), capture():
        assert sweep(USER, "read", ids=IDS) == control
    write_relationships([RelationshipTuple(ObjectRef(TEAM, "9"), "viewer", OTHER)])
    with capture():
        assert sweep(USER, "read", ids=IDS) == control


@EXACT
def test_exact_kinds_freshness(past_bound):
    unrelated = RelationshipTuple(ObjectRef(TEAM, "9"), "viewer", OTHER)
    with capture() as (counts, _):
        assert list(rows()) == [1]
        write_relationships([unrelated])
        assert list(rows()) == [1]
        assert list(counts.facts.values()) == [2, 2]
        with transaction.atomic():
            backend().delete_relationship(unrelated)
            for n in (3, 4):
                assert list(rows()) == [1]
                assert list(counts.facts.values()) == [n, n]
            write_relationships([FIRST])
            assert list(rows()) == [1, 2]
            transaction.set_rollback(True)
        before = Counter(counts.facts)
        assert list(rows()) == list(rows()) == [1]
        assert counts.facts == {pair: n + 1 for pair, n in before.items()}


@EXACT
@pytest.mark.parametrize(
    "options", [{"consistency": Consistency.FULLY_CONSISTENT}, {"at_zookie": Zookie("local", "1")}]
)
def test_explicit_consistency_reaches_no_scope(past_bound, settings, options):
    settings.REBAC_CHECK_ROW_SCOPE = settings.REBAC_CONSTANT_ARM_REACH = True
    settings.REBAC_EVEN_EXCLUSION_FACTS = True
    with capture() as (cold, _):
        assert list(rows(USER, "inspected")) == [1]
    assert len(cold.facts) == 1
    with (
        capture() as (counts, _),
        patch.object(read, "_row_scope_yes", side_effect=AssertionError("scope attempt")),
    ):
        assert backend().has_access(
            subject=USER, resource=ObjectRef(DOC, "1"), action="inspected", **options
        )
    assert not counts.dispatched and not counts.facts
    with capture() as (again, _):
        assert list(rows(USER, "inspected")) == [1]
    assert again.facts == cold.facts


@EXACT
@pytest.mark.contract("KEYS.embedded-reference")
@pytest.mark.parametrize("action", ["inspected", "delegated"])
def test_refinement_stays_out_of_compiler_built_predicates(past_bound, monkeypatch, action):
    grant = outside_grant()
    expr = prepare(USER, action)
    assert not expr.answers
    target, emit = read.Compiler.constant_target, rowscope._Keys.emit
    predicates, memos = {}, []

    def observe(compiler, question, *, inline=False):
        predicate = target(compiler, question, inline=inline)
        if inline:
            assert question == (FOLDER, "viewer", "2")
            assert (read.PROFILE_ANY, "viewer") in compiler.profile
            predicates[compiler] = Doc._base_manager.filter(predicate).query.sql_with_params()
        return predicate

    def record(keys):
        result = emit(keys)
        memos.append((predicates[keys.compiler], frozenset(keys.compiler._memo)))
        if keys._descriptions is not keys.compiler:
            assert not keys._descriptions._memo
        return result

    monkeypatch.setattr(read.Compiler, "constant_target", observe)
    monkeypatch.setattr(rowscope._Keys, "emit", record)
    visible = Doc._base_manager.filter(expr).order_by("pk").values_list("pk", flat=True)
    embedded = Doc._base_manager.filter(pk__in=visible).order_by("pk").values_list("pk", flat=True)
    with capture(False) as (_, reference):
        assert list(visible.all()) == [1]
    with capture() as (counts, sent):
        assert list(visible.all()) == list(embedded.all()) == [1]
        assert len(counts.facts) == 1
        assert counts.dispatched == {
            (DOC, action, origin, "lowered"): 1 for origin in ("root", "embedded")
        }
        assert len(memos) == 2 and memos[0] == memos[1]
        (sql, _), memo = memos[0]
        expected = {(FOLDER, "viewer")}
        if action == "delegated":
            expected.update({(FOLDER, "visible"), (FOLDER, "hidden")})
            assert any(a["label"] == "kept:delegated" for a in events(counts)[0]["arms"])
        assert "rebac_relationship" in sql and {entry[0] for entry in memo} == expected
        assert len(sent[1][0].encode()) <= len(reference[0][0].encode())
        assert sent[1][1] <= reference[0][1]
        grant()
        # Only the direct key condition may miss the new grant. The same
        # relation inside the live fixed-target predicate still admits row 4.
        assert list(visible.all()) == ([1, 2, 4] if action == "delegated" else [1, 4])
        assert list(embedded.all()) == [1, 2, 4]


@EXACT
def test_wrong_kind_is_caught(past_bound):
    write_relationships([FIRST, RelationshipTuple(ObjectRef(TEAM, "3"), "viewer", USER)])
    with capture(False):
        expected = sweep(USER, "read", ids=IDS)
    assert expected[1] == {1, 2, 3}
    probes = read._profile_probes

    def absent(using, named, questions):
        if questions[0][0] == read.PROFILE_ANY:
            return probes(using, named, questions)
        return (False,) * len(questions)

    with patch.object(read, "_profile_probes", absent), capture():
        observed = sweep(USER, "read", ids=IDS)
    assert observed != expected and observed[1] < expected[1]
    assert observed[-1] == observed[-2] < expected[-1]


@EXACT
def test_wrong_class_is_caught(past_bound):
    with capture(False):
        expected = sweep(USER, "read", ids=IDS)
    with patch.object(rowscope._Keys, "emit", return_value=rowscope._FALSE), capture():
        observed = sweep(USER, "read", ids=IDS)
    assert observed != expected and expected[1] == {1}
    assert observed == (Counter(), set(), 0, False, set(), set())


@pytest.fixture
def readers(settings, compiled_candidates):
    settings.REBAC_ACTOR_PROFILES = True
    # The two readers differ outside direct's reach, inside pair's.
    with (
        materialize(
            world(
                KINDS,
                [
                    edge("spec/doc:1#viewer@auth/user:1"),
                    edge("spec/doc:3#viewer@auth/user:2"),
                    edge("spec/folder:2#viewer@auth/user:2"),
                ],
                KIND_WORLD.rows,
            )
        ),
        evaluator_scope(),
    ):
        yield


def reader_queries(action):
    return [
        Doc._base_manager.filter(prepare(actor, action)).order_by("pk").values_list("pk", flat=True)
        for actor in (USER, OTHER)
    ]


@pytest.mark.contract("KEYS.structure", "KEYS.equal-rows")
def test_projected_key_shares_statements(readers):
    direct, pair = reader_queries("direct"), reader_queries("pair")
    with capture() as (counts, _):
        assert list(direct[0]) == [1]
        with patch.object(rowscope._Keys, "__init__", side_effect=AssertionError("rebuilt on hit")):
            assert list(direct[1]) == [3]
    assert {"builds": 1, "hits": 1, "evictions": 0}.items() <= counts.statements.items()
    first, second = events(counts)
    assert first["arms"] == second["arms"] == [{"kind": f"{DOC}#viewer", "label": "needed"}]
    with capture() as (counts, _):
        assert [list(q) for q in pair] == [[1], [2, 3]]
    assert {"builds": 2, "hits": 0, "evictions": 0}.items() <= counts.statements.items()


@pytest.mark.contract("KEYS.structure", "KEYS.equal-rows")
def test_compiled_key_is_unchanged(readers, monkeypatch):
    direct = reader_queries("direct")
    with capture(False) as (counts, _):
        for _ in range(2):
            assert [list(q.all()) for q in direct] == [[1], [3]]
    assert {"builds": 2, "hits": 2, "evictions": 0}.items() <= counts.statements.items()
    # The lowering inputs coincide, so the refusal can be shared. Its
    # template must still be the one for each reader's full profile.
    limits = rowscope._KEY_LIMITS[connection.vendor]
    monkeypatch.setitem(rowscope._KEY_LIMITS, connection.vendor, limits._replace(selects=0))
    with capture() as (counts, _):
        assert [list(q.all()) for q in direct] == [[1], [3]]
    assert counts.dispatched == {(DOC, "direct", "root", "compiled:size"): 2}
    assert {"builds": 0, "hits": 2, "evictions": 0}.items() <= counts.statements.items()


@EXACT
def test_exact_answers_are_separate_from_the_reference_key(past_bound, monkeypatch):
    # Fix the same conservative sample on both readers. The pair answers
    # differ, so neither reader can borrow the other's negative proof.
    original = read._read_profile

    def broad(policy, actor, using):
        profile = original(policy, actor, using)
        return read._Profile(frozenset({(read.PROFILE_ANY, "viewer")}), profile.named)

    monkeypatch.setattr(read, "_read_profile", broad)
    direct = reader_queries("pair")
    with capture() as (counts, _):
        for _ in range(2):
            assert [list(q.all()) for q in direct] == [[1], [2]]
    assert {"builds": 2, "hits": 2, "evictions": 0}.items() <= counts.statements.items()
    assert list(counts.facts.values()) == [1] * 4


@EXACT
def test_exact_kinds_before_grouping_and_sizing(settings, monkeypatch):
    settings.REBAC_ACTOR_PROFILES = True
    monkeypatch.setattr(read, "_PROFILE_ROWS", 1)
    scenario = world(
        """
        definition auth/user {}
        definition spec/team {
            relation editor: auth/user
            relation member: auth/user
        }
        definition spec/doc {
            relation viewer: auth/user
            relation editor: auth/user
            relation member: auth/user | auth/user:*
            permission read = (viewer + editor + member)
        }
        """,
        [
            edge("spec/team:1#member@auth/user:1"),
            edge("spec/team:1#editor@auth/user:1"),
            edge("spec/doc:1#viewer@auth/user:1"),
        ],
        [Row(DOC, "1")],
    )
    with materialize(scenario), evaluator_scope():
        expr = prepare(USER, "read")
        selection = Doc._base_manager.filter(expr).values_list("pk", flat=True)
        with capture(False) as (_, baseline):
            assert list(selection.all()) == [1]
        with capture() as (counts, actual):
            assert list(selection.all()) == [1]
        [event] = events(counts)
        # The negative editor disappears before grouping. The declared
        # wildcard still needs a live lookup even with a negative answer.
        assert {arm["kind"] for arm in event["arms"]} == {f"{DOC}#viewer", f"{DOC}#member"}
        assert len(actual[-1][0].encode()) <= len(baseline[0][0].encode())
        assert actual[-1][1] <= baseline[0][1]
        limits = rowscope._KEY_LIMITS[connection.vendor]
        monkeypatch.setitem(rowscope._KEY_LIMITS, connection.vendor, limits._replace(selects=1))
        with capture() as (refused, actual):
            assert list(selection.all()) == [1]
        assert not refused.facts and actual == baseline
        assert refused.dispatched == {(DOC, "read", "root", "compiled:size"): 1}


EMPTY = pytest.mark.contract("KEYS.false-root", "KEYS.equal-rows")
EMPTY_WORLD = world(
    """
    definition auth/user {}
    definition spec/role {
        relation member: auth/user
    }
    definition spec/doc {
        relation viewer: auth/user
        relation admin: spec/role // rebac:const=admin
        permission read = nil
        permission absent = viewer
        permission denied = (viewer & admin->member)
        permission fallback = (nil - viewer)
    }
    """,
    [edge("spec/doc:1#viewer@auth/user:1")],
    [Row(DOC, "1"), Row(DOC, "2")],
    projected=[edge(f"spec/doc:{i}#admin@spec/role:admin") for i in ("1", "2")],
)


@EMPTY
@pytest.mark.spicedb
@pytest.mark.parametrize("action", ["read", "absent", "denied"])
def test_false_root_sends_nothing(action, settings, oracle_channel):
    settings.REBAC_ACTOR_PROFILES = action == "absent"
    settings.REBAC_CONSTANT_ARM_REACH = action == "denied"
    actor = OTHER if action == "absent" else USER
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(EMPTY_WORLD)
    assert not any(oracle.check(subject(str(actor)), action, DOC, i) for i in ("1", "2"))
    terminals = [
        list,
        lambda q: list(q.iterator()),
        lambda q: q.count(),
        lambda q: q.exists(),
        lambda q: q.aggregate(n=Count("pk")),
        lambda q: q.aggregate(n=Sum("pk")),
    ]
    with materialize(EMPTY_WORLD), evaluator_scope():
        # Pay for the profile or reach answer before measuring the data read.
        expr = prepare(actor, action)
        if action == "denied":
            assert expr.answers == {QUESTION: False}
        for terminal, empty in zip(
            terminals, [[], [], 0, False, {"n": 0}, {"n": None}], strict=True
        ):
            with capture(False) as (_, reference):
                expected = terminal(rows(actor, action))
            assert len(reference) == 1
            for _ in range(2):
                with capture() as (counts, sent):
                    assert terminal(rows(actor, action)) == expected == empty
                assert not sent
                assert not counts.dispatched and not counts.rendered_not_sent
                assert counts.no_scope == {(DOC, action, "root", "empty"): 1}
                assert json.loads(counts.json_lines()) == {
                    "unit": None,
                    "resource_type": DOC,
                    "action": action,
                    "origin": "root",
                    "outcome": "empty",
                    "count": 1,
                }


@EMPTY
def test_false_scope_elsewhere_stays_local():
    def run():
        scope = backend().queryset_filter(model=Doc, subject=USER, action="read", using="default")
        outer = Doc._base_manager.order_by().values_list("pk", flat=True)
        inner = rows().order_by()
        return (
            list(outer.filter(Q(pk=1) | scope)),
            sorted(outer.exclude(scope)),
            sorted(
                outer.annotate(ok=Exists(inner.filter(pk=OuterRef("pk")))).values_list(
                    "ok", flat=True
                )
            ),
            outer.aggregate(total=Count("pk", filter=Exists(inner.filter(pk=OuterRef("pk"))))),
            sorted(outer.union(inner)),
            sorted(outer.difference(inner)),
            backend().held(subject=USER, resource_type=DOC, action="read", ids=("1", "2")),
        )

    with materialize(EMPTY_WORLD), evaluator_scope():
        with capture(False):
            control = run()
        with capture() as (counts, sent):
            assert (
                run()
                == control
                == ([1], [1, 2], [False, False], {"total": 0}, [1, 2], [1, 2], set())
            )
        assert len(sent) == 7 and all("(1 = 0)" in sql for sql, _ in sent)
        assert not counts.no_scope
        assert counts.dispatched == {
            (DOC, "read", "embedded", "lowered"): 6,
            (DOC, "read", "candidates", "lowered"): 1,
        }


@EMPTY
def test_aggregate_without_a_known_empty_value():
    class DatabaseSum(Sum):
        empty_result_set_value = NotImplemented

    with materialize(EMPTY_WORLD):
        with capture(False):
            expected = rows().aggregate(total=DatabaseSum("pk"))
        with capture() as (_, sent):
            assert rows().aggregate(total=DatabaseSum("pk")) == expected == {"total": None}
        assert len(sent) == 1


@EMPTY
@pytest.mark.contract("KEYS.fallback")
@pytest.mark.parametrize("first", [False, "keys"])
def test_shared_planner_bound_skips_only_keys_root(choices, settings, first):
    settings.REBAC_ACTOR_PROFILES = True
    actor = SubjectRef.of("auth/user", "3")
    # The profile removes both the fixed target and the ordinary viewer.
    # Prepare outside capture so the only possible dispatch is the root.
    query = Doc._base_manager.filter(prepare(actor, "blocked"))
    for mode in (first, False if first else "keys", first):
        with capture(mode) as (counts, sent):
            assert list(query.all()) == []
        if mode:
            assert not sent and counts.no_scope == {(DOC, "blocked", "root", "empty"): 1}
        else:
            [(sql, _)] = sent
            assert ("(SELECT FALSE)" if connection.vendor == "postgresql" else "(1 = 0)") in sql
    assert counts.statements["hits"] == 1


@EMPTY
@pytest.mark.contract("KEYS.fallback")
def test_false_fallback_root_sends_nothing():
    with materialize(EMPTY_WORLD), evaluator_scope():
        with capture(False) as (_, reference):
            assert list(rows(action="fallback")) == []
        assert "(1 = 0)" in reference[-1][0]
        with capture() as (counts, sent):
            assert rowscope.explain(Doc, USER, "fallback")["blocked"] == ["exclusion"]
            for _ in range(2):
                assert list(rows(action="fallback")) == []
        assert not sent and not counts.dispatched
        assert counts.no_scope == {(DOC, "fallback", "root", "empty"): 2}
        assert json.loads(counts.json_lines())["count"] == 2


@EMPTY
@pytest.mark.parametrize("method", ["update", "delete"])
def test_false_scope_in_a_write_is_unchanged(method):
    def run():
        query = Doc.objects.with_actor(USER).scoped()
        return query.update(label="unchanged") if method == "update" else query.delete()[0]

    with materialize(EMPTY_WORLD):
        with capture(False) as (_, reference):
            assert run() == 0
        with capture() as (counts, sent):
            assert run() == 0
        assert sent == reference and any("(1 = 0)" in sql for sql, _ in sent)
        assert counts.dispatched == {(DOC, "read", "other", "compiled:origin"): 1}


STRUCTURE = pytest.mark.contract("KEYS.structure", "KEYS.equal-rows")
SHARED = world(
    """
    definition auth/user {}
    definition spec/folder {
        relation viewer: auth/user
        relation documents: spec/doc // rebac:field=doc
        permission visible = documents->viewer
    }
    definition spec/doc {
        relation viewer: auth/user
        relation editor: auth/user
        relation manager: auth/user
        relation folder: spec/folder // rebac:field=folder
        relation linked: spec/folder
        relation flag: spec/doc // rebac:const={"target_id":"1","filters":{"label":"doc-1"}}
        permission active = authenticated
        permission write = (editor + manager)
        permission comment = (viewer + write)
        permission edit = editor
        permission read = (viewer + comment + write + edit)
        permission guarded = ((viewer & editor) + (viewer & manager))
        permission separate = (write & editor)
        permission flagged = ((viewer - flag->active) + (viewer & manager))
        permission flags = ((viewer - flag->active) + (manager - flag->active))
        permission paths = (folder->visible + linked->visible)
        permission mixed = (folder->viewer + linked->viewer)
    }
    """,
    [
        edge("spec/doc:1#viewer@auth/user:1"),
        edge("spec/doc:2#viewer@auth/user:1"),
        edge("spec/doc:1#editor@auth/user:1"),
        edge("spec/doc:3#manager@auth/user:1"),
        edge("spec/doc:3#viewer@auth/user:2"),
        edge("spec/doc:3#manager@auth/user:2"),
        edge("spec/doc:2#editor@auth/user:2"),
        edge("spec/doc:4#linked@spec/folder:1"),
        edge("spec/doc:1#linked@spec/folder:2"),
        edge("spec/folder:1#viewer@auth/user:1"),
        edge("spec/folder:2#viewer@auth/user:2"),
    ],
    [
        Row(FOLDER, "1"),
        Row(FOLDER, "2"),
        Row(DOC, "1", folder="1"),
        Row(DOC, "2"),
        Row(DOC, "3", folder="2"),
        Row(DOC, "4"),
    ],
    projected=[
        edge("spec/doc:1#flag@spec/doc:1"),
        edge("spec/doc:1#folder@spec/folder:1"),
        edge("spec/doc:3#folder@spec/folder:2"),
        edge("spec/folder:1#documents@spec/doc:1"),
        edge("spec/folder:2#documents@spec/doc:3"),
    ],
)


@STRUCTURE
@pytest.mark.spicedb
@pytest.mark.parametrize(
    "action", ["read", "guarded", "separate", "flagged", "flags", "paths", "mixed"]
)
def test_shared_conditions_cold_and_warm(action, settings, oracle_channel):
    settings.REBAC_ACTOR_PROFILES = False
    oracle = SpiceDB(oracle_channel)
    # Both readers are plain users. Project the built-in on the fixed row.
    oracle.materialize(
        world(
            SHARED.zed.removeprefix("use typechecking\n").replace(
                "permission active = authenticated", "relation active: auth/user:*"
            ),
            SHARED.facts,
            projected=[*SHARED.projected_facts, edge("spec/doc:1#active@auth/user:*")],
        )
    )
    with materialize(SHARED), evaluator_scope():
        for actor in (USER, OTHER, USER, OTHER):
            held = {i for i in IDS if oracle.check(subject(str(actor)), action, DOC, i)}
            ids = set(map(int, held))
            with capture(False) as (_, reference):
                control = sweep(actor, action, ids=IDS)
            with capture() as (counts, sent):
                assert sweep(actor, action, ids=IDS) == control
            assert control == (Counter(ids), ids, len(ids), bool(ids), held, held)
            assert counts.dispatched == {
                (DOC, action, "root", "lowered"): 4,
                (DOC, action, "candidates", "lowered"): 2,
            }
            for (sql, binds), (original, baseline) in zip(sent, reference, strict=True):
                assert len(sql.encode()) <= len(original.encode())
                assert binds <= baseline


@STRUCTURE
def test_alias_chain_writes_each_condition_once(monkeypatch):
    # The grouped editor + manager also has a direct alias of editor.
    limits = rowscope._KEY_LIMITS[connection.vendor]
    monkeypatch.setitem(rowscope._KEY_LIMITS, connection.vendor, limits._replace(selects=2))
    with materialize(SHARED), capture() as (counts, sent):
        assert list(rows()) == [1, 2, 3]
    assert counts.dispatched == {(DOC, "read", "root", "lowered"): 1}
    [(sql, _)] = sent
    assert len(re.findall(r'\bFROM ["`]rebac_relationship(?:registry)?["`]', sql)) == 2
    assert "rebac_ids_" not in sql
    [event] = events(counts)
    assert sorted(a["kind"] for a in event["arms"]) == [
        f"{DOC}#editor",
        f"{DOC}#manager",
        f"{DOC}#viewer",
    ]


@STRUCTURE
@pytest.mark.contract("KEYS.fallback", "COST.caches-bounded")
def test_kept_size_refusal_skips_expansion(choices, monkeypatch):
    # Sharing a fixed witness adds a SELECT at each reference in the
    # expanded budget. A hit must not reconstruct that expansion.
    selection = Doc._base_manager.filter(prepare(USER, "shared")).values_list("pk", flat=True)
    read.reset()  # Exclude the fixed-target probes used during preparation.
    with capture(False) as (control, reference):
        expected = sorted(selection.all())
    with monkeypatch.context() as patcher:
        limits = rowscope._KEY_LIMITS[connection.vendor]
        patcher.setitem(rowscope._KEY_LIMITS, connection.vendor, limits._replace(selects=2))
        # The unobserved refusal keeps an empty description. Filling it in
        # must replace its charge, just as if it had been observed initially.
        with override_settings(REBAC_ROW_SCOPE="keys"):
            assert sorted(selection.all()) == expected
        with capture() as (counts, sent):
            initial = counts.statements["bytes"]
            assert sorted(selection.all()) == expected
            complete = counts.statements["bytes"]
            with patch.object(rowscope._Keys, "__init__", side_effect=AssertionError("rebuilt")):
                assert sorted(selection.all()) == expected
        assert counts.statements["entries"] == control.statements["entries"] + 1
        assert counts.statements["bytes"] == complete > initial > control.statements["bytes"]
        assert counts.dispatched == {(DOC, "shared", "root", "compiled:size"): 2}
        assert {"builds": 0, "hits": 2, "evictions": 0}.items() <= counts.statements.items()
        assert sent == reference * 2
        read.reset()
        with capture() as (fresh, _):
            assert sorted(selection.all()) == expected
        assert fresh.statements["bytes"] == complete
    with capture() as (counts, _):
        assert sorted(selection.all()) == expected
    assert counts.dispatched == {(DOC, "shared", "root", "lowered"): 1}


@EXACT
@pytest.mark.contract("KEYS.fallback")
def test_size_refusal_asks_no_pairs_but_uses_later_answers(past_bound, monkeypatch):
    read_profile = read._read_profile

    def broad(policy, actor, using):
        profile = read_profile(policy, actor, using)
        return read._Profile(frozenset({(read.PROFILE_ANY, "viewer")}), profile.named)

    monkeypatch.setattr(read, "_read_profile", broad)
    limits = rowscope._KEY_LIMITS[connection.vendor]
    monkeypatch.setitem(rowscope._KEY_LIMITS, connection.vendor, limits._replace(selects=1))
    pair = reader_queries("pair")
    with capture(False) as (_, original):
        assert [list(q.all()) for q in pair] == [[1], [2]]
    with capture() as (counts, sent):
        assert [list(q.all()) for q in pair] == [[1], [2]]
    assert not counts.facts and len(sent) == 2 and sent == original
    assert {"builds": 0, "hits": 2, "evictions": 0}.items() <= counts.statements.items()
    assert counts.dispatched == {(DOC, "pair", "root", "compiled:size"): 2}
    # An eligible permission can now supply one negative per reader. The
    # previous refusal must not mask a plan that fits with those answers.
    with monkeypatch.context() as relaxed:
        relaxed.setitem(rowscope._KEY_LIMITS, connection.vendor, limits)
        with capture() as (counts, _):
            assert [list(q) for q in reader_queries("read")] == [[1], [2]]
        assert list(counts.facts.values()) == [1] * 6
    with capture() as (counts, _):
        assert [list(q.all()) for q in pair] == [[1], [2]]
    assert not counts.facts
    assert counts.dispatched == {(DOC, "pair", "root", "lowered"): 2}


@STRUCTURE
@pytest.mark.parametrize("action", ["paths", "mixed"])
def test_condition_at_two_places_is_named_once(action):
    # A native FK and a tuple's wire id both ask for the same grant or path.
    with materialize(SHARED), capture() as (counts, sent):
        assert list(rows(action=action)) == [1, 4]
    assert counts.dispatched == {(DOC, action, "root", "lowered"): 1}
    [(sql, _)] = sent
    assert sql.count("rebac_ids_") >= 3
    table = connection.ops.quote_name(Doc._meta.db_table)
    assert sql.count(f"JOIN {table}") == int(action == "paths")
    assert len(re.findall(r'\bFROM ["`]rebac_relationship(?:registry)?["`]', sql)) == 2
    [event] = events(counts)
    target = "visible" if action == "paths" else "viewer"
    child = (
        [f"{FOLDER}#documents->viewer", f"{DOC}#viewer"]
        if action == "paths"
        else [f"{FOLDER}#viewer"]
    )
    assert Counter(a["kind"] for a in event["arms"]) == Counter(
        [
            f"{DOC}#folder->{target}",
            f"{DOC}#linked->{target}",
            *child,
        ]
    )


@STRUCTURE
@pytest.mark.parametrize(
    "action,expected", [("guarded", [1]), ("flagged", [2]), ("separate", [1]), ("flags", [2, 3])]
)
def test_intersection_operand_is_not_absorbed(action, expected):
    with materialize(SHARED), capture() as (counts, sent):
        assert list(rows(action=action)) == expected
    assert counts.dispatched == {(DOC, action, "root", "lowered"): 1}
    [(sql, _)] = sent
    assert sql.count("rebac_ids_") >= 3
    if action == "flags":
        assert sql.count("COALESCE") == 1
    assert len(re.findall(r'\bFROM ["`]rebac_relationship(?:registry)?["`]', sql)) == (
        3 if action == "guarded" else 2
    )
