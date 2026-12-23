"""Union-local lookup sharing, observed through public reads and Django SQL capture."""

import json
import re
from contextlib import nullcontext
from dataclasses import replace
from io import StringIO

import pytest
from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.db import connection
from django.db.migrations.state import ProjectState
from django.test.utils import CaptureQueriesContext

from rebac import (
    ObjectRef,
    RelationshipTuple,
    SubjectRef,
    app_settings,
    backend,
    evaluator_scope,
    write_relationships,
)
from rebac.backends import reset_backend
from rebac.models import SchemaDefinition, SchemaOverride, SchemaPermission
from spec.app.models import Doc, Folder
from spec.scenarios.builtins import ANONYMOUS
from spec.scenarios.data import Definition, Relation, Row, Scenario
from spec.scenarios.grammar import binary, ref
from spec.scenarios.library import materialize
from spec.scenarios.review import FUTURE, PAST, edge, subject, world
from spec.surfaces import library
from spec.surfaces.spicedb import BuiltinSpiceDB, SpiceDB

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.spicedb]
ACTOR = SubjectRef.of("auth/user", "1")
USER = subject("auth/user:1")


def observed_rows(permission, actor=ACTOR):
    with CaptureQueriesContext(connection) as captured:
        ids = set(
            Doc.objects.with_actor(actor).with_action(permission).values_list("pk", flat=True)
        )
    # The final statement is the requested values projection, after any profile
    # preparation. Captured SQL is inspected, never executed by the test.
    return set(map(str, ids)), captured[-1]["sql"]


def relation_groups(sql):
    return [
        tuple(re.findall(r"'([^']+)'", names))
        for names in re.findall(r'"relation" IN \(([^)]+)\)', sql)
    ]


def tuple_selects(sql):
    return len(re.findall(r'\bFROM "rebac_relationship(?:registry)?"', sql))


@pytest.mark.contract("SEM.union", "SEM.intersection", "SEM.exclusion", "SEM.nested-groups")
def test_grouped_algebra_keeps_logical_relations(oracle_channel):
    scenario = world(
        """
        definition auth/user {}
        definition spec/group {
            relation member: auth/user | spec/group#member
        }
        definition spec/doc {
            relation alpha: auth/user | spec/group#member
            relation beta: spec/group#member | auth/user
            relation gamma: auth/user | spec/group#member
            permission only_a = alpha
            permission only_b = beta
            permission read = (alpha + beta)
            permission ungrouped = (only_a + only_b)
            permission both = ((alpha + beta) & alpha)
            permission difference = (alpha - beta)
            permission except_c = ((alpha + beta) - gamma)
            permission excluded = (gamma - (alpha + beta))
            permission even = (gamma - (gamma - (alpha + beta)))
        }
        """,
        [
            edge("spec/group:root#member@spec/group:leaf#member"),
            edge("spec/group:leaf#member@auth/user:2"),
            *(
                edge(f"spec/doc:{mask + 1}#{name}@{actor}")
                for mask in range(8)
                for bit, name in enumerate(("alpha", "beta", "gamma"))
                if mask & (1 << bit)
                for actor in ("auth/user:1", "spec/group:root#member")
            ),
            edge("spec/doc:99#beta@auth/user:1"),  # tuple-only point identity
        ],
        [Row("spec/doc", str(i)) for i in range(1, 9)],
    )
    permissions = ("read", "ungrouped", "both", "difference", "except_c", "excluded", "even")
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope():
        for actor in (USER, subject("auth/user:2"), subject("auth/user:3")):
            ref = SubjectRef.of(actor.type, actor.id)
            expected = {}
            for permission in permissions:
                expected[permission] = oracle.resources(actor, permission, "spec/doc")
                assert library.resources(actor, permission, "spec/doc") == (
                    expected[permission] - {"99"}
                )
                for id_ in (*map(str, range(1, 9)), "99"):
                    assert library.decision(actor, permission, "spec/doc", id_) == oracle.decision(
                        actor, permission, "spec/doc", id_
                    ), (actor, permission, id_)
            assert expected["read"] == expected["ungrouped"]
            assert backend().held_many(
                subject=ref,
                actions=permissions,
                resource_type="spec/doc",
                ids=tuple(map(str, range(1, 9))),
            ) == {name: ids - {"99"} for name, ids in expected.items()}
        # Only beta is held on 3: sharing read must never populate alpha's memo/cache.
        assert library.decision(USER, "both", "spec/doc", "3") == ("NO_PERMISSION", ())
        assert library.decision(USER, "alpha", "spec/doc", "3") == ("NO_PERMISSION", ())
        if not app_settings.REBAC_ROW_SCOPE:
            # These relations occur in several unions and keep shared id sets.
            assert relation_groups(observed_rows("read")[1]) == []
            assert relation_groups(observed_rows("ungrouped")[1]) == []


@pytest.mark.contract(
    "COST.same-shape-union", "COST.converted-id-set", "SEM.union", "SEM.nested-groups"
)
def test_thirty_relations_share_one_direct_lookup(oracle_channel, record_property):
    names = tuple(f"role_{i:02d}" for i in range(30))
    scenario = world(
        "definition auth/user {}\n"
        "definition spec/group {\nrelation member: auth/user | spec/group#member\n}\n"
        "definition spec/doc {\n"
        + "\n".join(f"relation {name}: auth/user | spec/group#member" for name in names)
        + "\npermission read = ("
        + " + ".join(names)
        + ")\n}",
        [
            *(edge(f"spec/doc:{i + 1}#{name}@auth/user:1") for i, name in enumerate(names)),
            edge("spec/group:root#member@spec/group:leaf#member"),
            edge("spec/group:leaf#member@auth/user:1"),
            edge("spec/doc:31#role_00@spec/group:root#member"),
        ],
        [Row("spec/doc", str(i)) for i in range(1, 33)],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    expected = oracle.resources(USER, "read", "spec/doc")
    assert expected == set(map(str, range(1, 32)))
    with materialize(scenario), library.observation_scope():
        actual, sql = observed_rows("read")
        assert actual == expected
        # One grouped direct read and the recursive member seed/step. The
        # original relation names must all remain in the single IN condition.
        if not app_settings.REBAC_ROW_SCOPE:
            assert relation_groups(sql) == [names]
            assert tuple_selects(sql) == 3
            if connection.vendor == "postgresql":
                assert re.search(r'"rebac_ids_[^"]+" AS MATERIALIZED \(', sql)
        record_property(
            "spec.grouped_sql",
            json.dumps({"characters": len(sql), "tuple_selects": tuple_selects(sql)}),
        )
        for call in (
            lambda: Doc.objects.with_actor(ACTOR).count(),
            lambda: backend().held(
                subject=ACTOR,
                action="read",
                resource_type="spec/doc",
                ids=tuple(map(str, range(1, 33))),
            ),
            lambda: backend().check_access(
                subject=ACTOR, action="read", resource=ObjectRef("spec/doc", "1")
            ),
        ):
            with CaptureQueriesContext(connection) as captured:
                call()
            if app_settings.REBAC_ROW_SCOPE:
                continue
            statements = [q["sql"] for q in captured if relation_groups(q["sql"]) == [names]]
            # An enabled bounded walk may answer a point before SQL compilation.
            if not statements and app_settings.REBAC_BOUNDED_WALK:
                continue
            assert statements
            assert all(tuple_selects(statement) == 3 for statement in statements)


@pytest.mark.contract(
    "COST.same-shape-union", "COST.distinct-id-sets", "SEM.union", "SEM.arrow-to-relation"
)
def test_shared_union_relations_and_arrow_targets_keep_one_id_set(oracle_channel):
    scenario = Scenario(
        definitions=(
            Definition("auth/user"),
            Definition(
                "spec/folder",
                (Relation("editor", ("auth/user",)), Relation("reader", ("auth/user",))),
                (("read", "(editor + reader)"),),
            ),
            Definition(
                "spec/doc",
                (
                    Relation("editor", ("auth/user",)),
                    Relation("reader", ("auth/user",)),
                    Relation("owner", ("auth/user",)),
                    Relation("folder", ("spec/folder",), field="folder"),
                ),
                (
                    ("read", "(editor + reader)"),
                    ("write", "(editor + owner)"),
                    ("both", "(read + write)"),
                    ("inherited", "(folder->read + folder->editor)"),
                ),
            ),
        ),
        rows=(
            Row("spec/folder", "1"),
            Row("spec/doc", "1", folder="1"),
            Row("spec/doc", "2", folder="1"),
            Row("spec/doc", "3"),
        ),
        facts=(
            edge("spec/doc:1#editor@auth/user:1"),
            edge("spec/doc:2#reader@auth/user:1"),
            edge("spec/doc:3#owner@auth/user:1"),
            edge("spec/folder:1#editor@auth/user:1"),
            edge("spec/folder:1#reader@auth/user:1"),
        ),
        universe=(("auth/user", ("1",)), ("spec/folder", ("1",)), ("spec/doc", ("1", "2", "3"))),
        actors=(USER,),
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope():
        for permission in ("read", "write", "both", "inherited"):
            actual, sql = observed_rows(permission)
            assert actual == oracle.resources(USER, permission, "spec/doc")
            if not app_settings.REBAC_ROW_SCOPE:
                assert relation_groups(sql) == []
                assert len(re.findall(r""""relation"\s*=\s*'editor'""", sql)) == 1
                if connection.vendor == "postgresql":
                    # Shared sets and explicit candidate fences keep their
                    # definitions; a singly used ordinary set is placed at its
                    # reference so the planner need not expand the CTE chain.
                    for name, fenced in re.findall(
                        r'("rebac_ids_[^"]+") AS (MATERIALIZED )?\(', sql
                    ):
                        references = re.findall(rf"\b(?:FROM|JOIN) {re.escape(name)}(?!\.)", sql)
                        assert fenced or len(references) > 1


@pytest.mark.contract("COST.same-shape-union", "SEM.exclusion")
def test_group_inside_exclusion_is_one_lookup(oracle_channel):
    scenario = world(
        """
        definition auth/user {}
        definition spec/doc {
            relation alpha: auth/user
            relation beta: auth/user
            relation gamma: auth/user
            permission read = (gamma - (alpha + beta))
        }
        """,
        [
            *(edge(f"spec/doc:{i}#gamma@auth/user:1") for i in range(1, 4)),
            edge("spec/doc:1#alpha@auth/user:1"),
            edge("spec/doc:2#beta@auth/user:1"),
        ],
        [Row("spec/doc", str(i)) for i in range(1, 4)],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope():
        actual, sql = observed_rows("read")
        assert actual == oracle.resources(USER, "read", "spec/doc") == {"3"}
        if not app_settings.REBAC_ROW_SCOPE:
            assert relation_groups(sql) == [("alpha", "beta")]
            assert tuple_selects(sql) == 2
            assert re.search(r"\bNOT\s*(?:\(\s*)*EXISTS\b", sql) and "NOT IN" not in sql


@pytest.mark.contract(
    "COST.same-shape-union", "SEM.caveat-union", "SEM.expiration-absent", "SEM.wildcard-concrete"
)
@pytest.mark.parametrize("different", ["caveat", "expiration", "wildcard", "subject_set", "type"])
def test_complete_shapes_bound_groups(oracle_channel, different):
    shapes = {
        "caveat": ("auth/user with first", "auth/user with second"),
        "expiration": ("auth/user", "auth/user with expiration"),
        "wildcard": ("auth/user", "auth/user | auth/user:*"),
        "subject_set": ("spec/group#member", "spec/group#other"),
        "type": ("auth/user", "spec/person"),
    }
    same, other = shapes[different]
    facts = []
    for i, name in enumerate(("alpha", "beta", "gamma"), 1):
        target = "auth/user:1"
        options = {}
        if different == "caveat":
            options = {"caveat": "second" if name == "gamma" else "first"}
        elif different == "expiration" and name == "gamma":
            options = {"expires_at": PAST}
        elif different == "wildcard" and name == "gamma":
            target = "auth/user:*"
        elif different == "subject_set":
            target = "spec/group:root#" + ("other" if name == "gamma" else "member")
        elif different == "type" and name == "gamma":
            target = "spec/person:1"
        facts.append(edge(f"spec/doc:{i}#{name}@{target}", **options))
    if different == "expiration":
        facts.append(edge("spec/doc:4#gamma@auth/user:1", expires_at=FUTURE))
    scenario = world(
        f"""
        use expiration
        caveat first(on bool) {{ on }}
        caveat second(other bool) {{ other }}
        definition auth/user {{}}
        definition spec/person {{}}
        definition spec/group {{
            relation member: auth/user
            relation other: auth/user
        }}
        definition spec/doc {{
            relation alpha: {same}
            relation beta: {same}
            relation gamma: {other}
            permission read = (alpha + beta + gamma)
            permission alias_a = alpha
            permission alias_b = beta
            permission alias_c = gamma
            permission ungrouped = (alias_a + alias_b + alias_c)
        }}
        """,
        [
            *facts,
            edge("spec/group:root#member@auth/user:1"),
            edge("spec/group:root#other@auth/user:2"),
        ],
        [Row("spec/doc", str(i)) for i in range(1, 5)],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope():
        for context in (None, {"on": True, "other": False}, {"on": False, "other": True}):
            for actor in (USER, subject("auth/user:2"), subject("spec/person:1")):
                for id_ in map(str, range(1, 5)):
                    expected = oracle.decision(actor, "read", "spec/doc", id_, context)
                    assert library.decision(actor, "read", "spec/doc", id_, context) == expected
                    assert (
                        library.decision(actor, "ungrouped", "spec/doc", id_, context) == expected
                    )
        # Compile with the context that makes caveated arms visible too.
        with CaptureQueriesContext(connection) as captured:
            backend().held(
                subject=ACTOR,
                action="read",
                resource_type="spec/doc",
                ids=("1", "2", "3", "4"),
                context={"on": True, "other": True},
            )
        if not app_settings.REBAC_ROW_SCOPE:
            groups = relation_groups(captured[-1]["sql"])
            assert ("alpha", "beta") in groups
            assert all("gamma" not in group for group in groups)


@pytest.mark.contract(
    "COST.same-shape-union", "COST.profile-one-statement", "CFG.scope-invariant-fresh"
)
@pytest.mark.parametrize("wildcard,broad", [(False, False), (True, False), (False, True)])
def test_profile_prunes_each_member_before_grouping(oracle_channel, wildcard, broad):
    shape = "auth/user | auth/user:*" if wildcard else "auth/user"
    scenario = world(
        "definition auth/user {}\ndefinition spec/profile {\nrelation beta: auth/user\n}\n"
        "definition spec/doc {\n"
        + "\n".join(f"relation {name}: {shape}" for name in ("alpha", "beta", "gamma"))
        + "\npermission read = (alpha + beta + gamma)\n}",
        [
            *(
                [edge(f"spec/profile:{i}#beta@auth/user:1") for i in range(1001)]
                if broad
                else [edge("spec/doc:1#beta@auth/user:1")]
            ),
            edge("spec/doc:2#gamma@auth/user:1"),
        ],
        [Row("spec/doc", str(i)) for i in range(1, 4)],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), evaluator_scope():
        actual, sql = observed_rows("read")
        assert (
            actual == oracle.resources(USER, "read", "spec/doc") == ({"2"} if broad else {"1", "2"})
        )
        if not app_settings.REBAC_ROW_SCOPE:
            assert relation_groups(sql) == [
                ("beta", "gamma")
                if app_settings.REBAC_ACTOR_PROFILES
                else ("alpha", "beta", "gamma")
            ]
            if app_settings.REBAC_ACTOR_PROFILES:
                assert tuple_selects(sql) == (2 if wildcard else 1)


@pytest.mark.contract(
    "COST.same-shape-union",
    "SEM.caveat-union",
    "SEM.expiration-alternatives",
    "SEM.wildcard-concrete",
)
@pytest.mark.parametrize("expiring", [False, True])
def test_matching_caveats_wildcards_and_expiration_share_liveness(oracle_channel, expiring):
    shape = (
        "auth/user with expiration | auth/user:* with expiration | auth/user | auth/user:*"
        if expiring
        else "auth/user with gate | auth/user:* with gate"
    )
    scenario = world(
        f"""
        use expiration
        caveat gate(on bool) {{ on }}
        definition auth/user {{}}
        definition spec/doc {{
            relation alpha: {shape}
            relation beta: {shape}
            permission read = (alpha + beta)
            permission alias_a = alpha
            permission alias_b = beta
            permission ungrouped = (alias_a + alias_b)
        }}
        """,
        [
            edge(
                "spec/doc:1#alpha@auth/user:1",
                **({"expires_at": FUTURE} if expiring else {"caveat": "gate"}),
            ),
            edge(
                "spec/doc:2#beta@auth/user:1",
                **(
                    {"expires_at": PAST}
                    if expiring
                    else {"caveat": "gate", "context": (("on", False),)}
                ),
            ),
            edge(
                "spec/doc:3#beta@auth/user:*",
                **(
                    {"expires_at": FUTURE}
                    if expiring
                    else {"caveat": "gate", "context": (("on", True),)}
                ),
            ),
            edge(
                "spec/doc:4#alpha@auth/user:1",
                **(
                    {"expires_at": PAST}
                    if expiring
                    else {"caveat": "gate", "context": (("on", False),)}
                ),
            ),
        ],
        [Row("spec/doc", str(i)) for i in range(1, 5)],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope():
        for actor in (USER, subject("auth/user:2")):
            for context in (None, {"on": True}, {"on": False}):
                for id_ in map(str, range(1, 5)):
                    expected = oracle.decision(actor, "read", "spec/doc", id_, context)
                    for permission in ("read", "ungrouped"):
                        assert (
                            library.decision(actor, permission, "spec/doc", id_, context)
                            == expected
                        )
        actual, sql = observed_rows("read")
        assert (
            actual
            == oracle.resources(USER, "read", "spec/doc")
            == ({"1", "3"} if expiring else {"3"})
        )
        if not app_settings.REBAC_ROW_SCOPE:
            assert relation_groups(sql) == [("alpha", "beta")]
            assert tuple_selects(sql) == 1


@pytest.mark.contract("SEM.nested-groups", "SEM.intersection", "COST.same-shape-union")
def test_recursive_relations_keep_their_own_closure_keys(oracle_channel):
    shape = "auth/user | spec/group#alpha | spec/group#beta"
    scenario = world(
        f"""
        definition auth/user {{}}
        definition spec/group {{
            relation alpha: {shape}
            relation beta: {shape}
            permission read = (alpha + beta)
            permission both = ((alpha + beta) & alpha)
            permission difference = (alpha - beta)
        }}
        """,
        [
            edge("spec/group:leaf#beta@auth/user:1"),
            edge("spec/group:root#alpha@spec/group:leaf#alpha"),
            edge("spec/group:root#beta@spec/group:leaf#beta"),
            edge("spec/group:other#alpha@spec/group:leaf#beta"),
        ],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope():
        for permission in ("read", "both", "difference"):
            for id_ in ("leaf", "root", "other"):
                assert library.decision(USER, permission, "spec/group", id_) == oracle.decision(
                    USER, permission, "spec/group", id_
                )
        assert library.decision(USER, "both", "spec/group", "root") == ("NO_PERMISSION", ())


@pytest.mark.contract("SEM.subject-set-actor-self", "COST.same-shape-union")
def test_reflexive_seed_stays_out_of_group(oracle_channel):
    scenario = world(
        """
        definition auth/user {}
        definition spec/doc {
            relation alpha: auth/user
            relation beta: auth/user
            relation gamma: auth/user
            permission read = (alpha + beta + gamma)
            permission both = ((alpha + beta) & beta)
        }
        """,
        rows=[Row("spec/doc", "1"), Row("spec/doc", "2")],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    actor = subject("spec/doc:1#alpha")
    with materialize(scenario), library.observation_scope():
        for permission in ("read", "both"):
            assert library.resources(actor, permission, "spec/doc") == oracle.resources(
                actor, permission, "spec/doc"
            )
            for id_ in ("1", "2"):
                assert library.decision(actor, permission, "spec/doc", id_) == oracle.decision(
                    actor, permission, "spec/doc", id_
                )


@pytest.mark.contract(
    "WRITE.override-extend", "WRITE.override-active-window", "COST.same-shape-union"
)
@pytest.mark.parametrize("grouped", [False, True])
def test_tagged_union_retains_its_deadline(oracle_channel, tmp_path, monkeypatch, grouped):
    base_read = "(alpha + beta)" if grouped else "alpha"
    base = f"""
        definition auth/user {{}}
        definition spec/doc {{
            relation alpha: auth/user
            relation beta: auth/user
            relation gamma: auth/user
            permission read = {base_read}
        }}
    """
    facts = [
        edge(f"spec/doc:{i}#{name}@auth/user:1")
        for i, name in enumerate(("alpha", "beta", "gamma"), 1)
    ]
    scenario = world(base, facts, [Row("spec/doc", str(i)) for i in range(1, 4)])
    source = tmp_path / "permissions.zed"
    source.write_text(scenario.zed)
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    with materialize(scenario):
        call_command("rebac", "sync", stdout=StringIO(), stderr=StringIO())
        reset_backend()
        target = SchemaPermission.objects.get(definition__resource_type="spec/doc", name="read")
        override = SchemaOverride.objects.create(
            kind=SchemaOverride.KIND_EXTEND,
            target_ct=ContentType.objects.get_for_model(target),
            target_pk=target.pk,
            expression="gamma" if grouped else "(beta + gamma)",
            reason="grouping deadline regression",
            expires_at=FUTURE,
        )
        oracle = SpiceDB(oracle_channel)
        oracle.materialize(
            world(base.replace(f"read = {base_read}", "read = (alpha + beta + gamma)"), facts)
        )
        actual, sql = observed_rows("read")
        assert actual == oracle.resources(USER, "read", "spec/doc") == {"1", "2", "3"}
        if not app_settings.REBAC_ROW_SCOPE:
            assert relation_groups(sql) == ([("alpha", "beta")] if grouped else [])
            assert FUTURE.date().isoformat() in sql
        for id_ in ("1", "2", "3"):
            assert library.decision(USER, "read", "spec/doc", id_) == oracle.decision(
                USER, "read", "spec/doc", id_
            )
        override.expires_at = PAST
        override.save()
        oracle = SpiceDB(oracle_channel)
        oracle.materialize(scenario)
        actual, sql = observed_rows("read")
        assert (
            actual
            == oracle.resources(USER, "read", "spec/doc")
            == ({"1", "2"} if grouped else {"1"})
        )
        if not app_settings.REBAC_ROW_SCOPE:
            assert relation_groups(sql) == ([("alpha", "beta")] if grouped else [])
        for id_ in ("1", "2", "3"):
            assert library.decision(USER, "read", "spec/doc", id_) == oracle.decision(
                USER, "read", "spec/doc", id_
            )


@pytest.mark.contract(
    "SEM.builtin-name-shadowing",
    "SEM.authenticated-builtin",
    "SEM.anonymous-builtin",
    "COST.same-shape-union",
)
@pytest.mark.parametrize("builtin", ["anonymous", "authenticated"])
@pytest.mark.parametrize("walk", [False, "prove", "decide"])
@pytest.mark.usefixtures("supported_startup_models")
def test_builtin_relation_names_never_become_stored_union_members(
    oracle_channel, builtin, walk, settings, tmp_path, monkeypatch
):
    # The walk is this regression's dimension; all other mechanisms retain
    # their run-level configuration, including the row scope.
    settings.REBAC_BOUNDED_WALK = walk
    # The existing test-owned translation gives SpiceDB concrete/wildcard
    # relations for the actor-state terms, independently of stored namesakes.
    scenario = Scenario(
        definitions=(
            Definition("auth/user"),
            Definition("auth/anonymous"),
            Definition(
                "spec/doc",
                (Relation(builtin, ("auth/user",)), Relation("viewer", ("auth/user",))),
                (
                    ("alias_viewer", ref("viewer")),
                    ("read", binary("union", ref(builtin), ref("viewer"))),
                    ("split", binary("union", ref(builtin), ref("alias_viewer"))),
                ),
            ),
        ),
        rows=tuple(Row("spec/doc", str(i)) for i in range(1, 4)),
        facts=(
            edge("spec/doc:1#viewer@auth/user:1"),
            edge(f"spec/doc:2#{builtin}@auth/user:1"),
        ),
        universe=(
            ("auth/user", ("1", "2")),
            ("auth/anonymous", ("*",)),
            ("spec/doc", ("1", "2", "3")),
        ),
        actors=(ANONYMOUS, USER, subject("auth/user:2")),
    )
    oracle = BuiltinSpiceDB(oracle_channel)
    oracle.materialize(scenario)
    clean = replace(
        scenario,
        definitions=(
            *scenario.definitions[:2],
            Definition(
                "spec/doc",
                (Relation("viewer", ("auth/user",)),),
                (
                    ("alias_viewer", ref("viewer")),
                    ("read", ref("viewer")),
                    ("split", ref("alias_viewer")),
                ),
            ),
        ),
        facts=scenario.facts[:1],
    )
    source = tmp_path / "permissions.zed"
    source.write_text(
        clean.zed.replace("// @rebac_package: spec\n", "// @rebac_package: spec.app\n")
    )
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    with materialize(clean):
        call_command("rebac", "sync", stdout=StringIO(), stderr=StringIO())
        definition = SchemaDefinition.objects.get(resource_type="spec/doc")
        # Only historical model state can reproduce pre-0.42.4 stored rows;
        # current schema admission and ordinary ORM writes refuse this name.
        historical = ProjectState.from_apps(apps).apps
        historical.get_model("rebac", "SchemaRelation").objects.create(
            definition_id=definition.pk, name=builtin, allowed_subjects=[{"type": "auth/user"}]
        )
        for name, other in (("read", "viewer"), ("split", "alias_viewer")):
            historical.get_model("rebac", "SchemaPermission").objects.filter(
                definition_id=definition.pk, name=name
            ).update(expression=f"({builtin} + {other})")
        reset_backend()
        write_relationships([RelationshipTuple(ObjectRef("spec/doc", "2"), builtin, ACTOR)])
        _assert_builtin_reads(scenario, oracle, builtin)


def _assert_builtin_reads(scenario, oracle, builtin):
    with library.observation_scope():
        for actor in scenario.actors:
            expected = oracle.resources(actor, "read", "spec/doc")
            state_holds = (actor == ANONYMOUS) == (builtin == "anonymous")
            assert expected == (
                {"1", "2", "3"} if state_holds else {"1"} if actor == USER else set()
            )
            for permission in ("read", "split"):
                assert library.resources(actor, permission, "spec/doc") == expected
                for id_ in ("1", "2", "3"):
                    assert library.check(actor, permission, "spec/doc", id_) == oracle.check(
                        actor, permission, "spec/doc", id_
                    )
            ref_actor = SubjectRef.of(actor.type, actor.id)
            assert (
                backend().held(
                    subject=ref_actor, action="read", resource_type="spec/doc", ids=("1", "2", "3")
                )
                == expected
            )
            assert backend().held_many(
                subject=ref_actor,
                actions=("read", "split"),
                resource_type="spec/doc",
                ids=("1", "2", "3"),
            ) == {"read": expected, "split": expected}
            if not app_settings.REBAC_ROW_SCOPE and actor == USER:
                assert relation_groups(observed_rows("read", ref_actor)[1]) == []


@pytest.mark.contract("COST.same-shape-union", "CFG.scope-invariant-fresh", "SEM.exclusion")
@pytest.mark.parametrize("even_exclusion_facts", [False, True])
def test_partial_profile_pruning_under_even_exclusion(
    oracle_channel,
    settings,
    even_exclusion_facts,
):
    # This switch is the subject of the case; vendor/layout/other mechanisms
    # retain their run-level settings. Alpha's wildcard shape survives its
    # absent profile while beta and gamma retain their full shapes. The actual
    # wildcard grant belongs to beta: wildcard facts also populate the profile.
    settings.REBAC_EVEN_EXCLUSION_FACTS = even_exclusion_facts
    scenario = world(
        """
        definition auth/user {}
        definition spec/group {
            relation member: auth/user | spec/group#member
        }
        definition spec/doc {
            relation universe: auth/user
            relation alpha: auth/user | auth/user:* | spec/group#member
            relation beta: auth/user | auth/user:* | spec/group#member
            relation gamma: auth/user | auth/user:* | spec/group#member
            permission read = (universe - (universe - (alpha + beta + gamma)))
        }
        """,
        [
            *(
                edge(f"spec/doc:{i}#universe@auth/user:{actor}")
                for i in range(1, 6)
                for actor in (1, 2)
            ),
            edge("spec/doc:1#beta@auth/user:*"),
            edge("spec/doc:2#beta@auth/user:1"),
            edge("spec/doc:3#gamma@auth/user:1"),
            edge("spec/doc:4#alpha@auth/user:2"),
        ],
        [Row("spec/doc", str(i)) for i in range(1, 6)],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), evaluator_scope():
        actual, sql = observed_rows("read")
        assert actual == oracle.resources(USER, "read", "spec/doc") == {"1", "2", "3"}
        for actor in (USER, subject("auth/user:2")):
            for id_ in map(str, range(1, 6)):
                assert library.decision(actor, "read", "spec/doc", id_) == oracle.decision(
                    actor, "read", "spec/doc", id_
                )
        if not app_settings.REBAC_ROW_SCOPE:
            pruned = even_exclusion_facts and app_settings.REBAC_ACTOR_PROFILES
            assert relation_groups(sql) == [
                ("beta", "gamma") if pruned else ("alpha", "beta", "gamma")
            ]
            if pruned:
                # Alpha's surviving wildcard still has its own lookup.
                assert " = 'alpha'" in sql


@pytest.mark.contract("COST.converted-id-set", "COST.scope-set-once", "SEM.direct-relation")
@pytest.mark.parametrize("nested", [False, True])
def test_candidate_conversion_and_read_scope_are_materialized_on_postgres(oracle_channel, nested):
    scenario = Scenario(
        definitions=(
            Definition("auth/user"),
            Definition("spec/folder", (Relation("viewer", ("auth/user",)),), (("read", "viewer"),)),
            Definition(
                "spec/doc",
                (
                    Relation("viewer", ("auth/user",)),
                    Relation("folder", ("spec/folder",), field="folder"),
                ),
                (("read", "(viewer & folder->read)" if nested else "viewer"),),
            ),
        ),
        facts=(
            *(edge(f"spec/doc:{i}#viewer@auth/user:1") for i in range(1, 51, 2)),
            edge("spec/folder:1#viewer@auth/user:1"),
        ),
        rows=(
            Row("spec/folder", "1"),
            Row("spec/folder", "2"),
            *(Row("spec/doc", str(i), folder="1" if i % 4 < 2 else "2") for i in range(1, 51)),
        ),
        universe=(
            ("auth/user", ("1",)),
            ("spec/folder", ("1", "2")),
            ("spec/doc", tuple(map(str, range(1, 51)))),
        ),
        actors=(USER,),
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    expected = oracle.resources(USER, "read", "spec/doc")
    with materialize(scenario), library.observation_scope():
        actual, sql = observed_rows("read")
        assert actual == expected
        with CaptureQueriesContext(connection) as captured:
            assert backend().held_many(
                subject=ACTOR,
                actions=("read",),
                resource_type="spec/doc",
                ids=tuple(map(str, range(1, 51))),
            ) == {"read": expected}
        if not app_settings.REBAC_ROW_SCOPE:
            statements = [sql]
            if not app_settings.REBAC_BOUNDED_WALK:
                statements.append(captured[-1]["sql"])
            for statement in statements:
                assert relation_groups(statement) == []
                assert "NOT MATERIALIZED" not in statement
                # The candidate conversion, and for the scope read also the
                # readable set its membership selects from. held_many binds
                # candidate slots and keeps its scope inline.
                assert len(re.findall(r'"rebac_ids_[^"]+" AS MATERIALIZED \(', statement)) == (
                    (2 if statement is sql else 1) if connection.vendor == "postgresql" else 0
                )
                if connection.vendor == "postgresql" and not app_settings.REBAC_TRUSTED_IDS:
                    # The nested target is not fenced, but its guard must not
                    # also be copied into a projected-column NULL filter.
                    # held_many also has a Boolean CASE, whose ELSE is False.
                    assert statement.count("ELSE NULL END") == (2 if nested else 1)


# Folder grant shapes a nested read must decide exactly as the oracle does.
FOLDER_GRANTS = {
    # The folder grant is held on every folder through a constant arm.
    "type_wide": ("(viewer + admin->staff)", (edge("spec/doc:9#staff@auth/user:1"),)),
    "type_wide_excluded": (
        "((viewer + admin->staff) - banned)",
        (edge("spec/doc:9#staff@auth/user:1"), edge("spec/folder:1#banned@auth/user:1")),
    ),
    "object": ("viewer", (edge("spec/folder:1#viewer@auth/user:1"),)),
    "caveated": ("viewer", (edge("spec/folder:1#viewer@auth/user:1", caveat="flag"),)),
    "expiring": (
        "viewer",
        (
            edge("spec/folder:1#viewer@auth/user:1", expires_at=FUTURE),
            edge("spec/folder:2#viewer@auth/user:1", expires_at=PAST),
        ),
    ),
    "wildcard": ("viewer", (edge("spec/folder:2#viewer@auth/user:*"),)),
    "negative": ("viewer", (edge("spec/folder:1#viewer@auth/user:2"),)),
}


@pytest.mark.contract(
    "COST.scope-set-once",
    "COST.covered-read",
    "SEM.arrow-to-relation",
    "DIV.enumeration-definite",
)
@pytest.mark.parametrize("grant", sorted(FOLDER_GRANTS))
def test_nested_read_scopes_match_oracle_as_materialized_sets(oracle_channel, grant):
    expression, facts = FOLDER_GRANTS[grant]
    folder_of = {pk: str(pk % 3 + 1) for pk in range(1, 10)}
    scenario = world(
        f"""
        use expiration
        caveat flag(on bool) {{ on }}
        definition auth/user {{}}
        definition spec/folder {{
            relation viewer: auth/user | auth/user:* | auth/user with flag | auth/user with expiration
            relation banned: auth/user
            relation admin: spec/doc // rebac:const=9
            permission read = {expression}
        }}
        definition spec/doc {{
            relation viewer: auth/user
            relation staff: auth/user
            relation folder: spec/folder // rebac:field=folder
            permission read = (viewer + folder->read)
        }}
        """,
        [*facts, *(edge(f"spec/doc:{pk}#viewer@auth/user:1") for pk in (2, 5, 8))],
        [
            *(Row("spec/folder", value) for value in ("1", "2", "3")),
            *(Row("spec/doc", str(pk), folder=folder) for pk, folder in folder_of.items()),
        ],
        projected=[
            *(
                edge(f"spec/doc:{pk}#folder@spec/folder:{folder}")
                for pk, folder in folder_of.items()
            ),
            *(edge(f"spec/folder:{value}#admin@spec/doc:9") for value in ("1", "2", "3")),
        ],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    folders = oracle.resources(USER, "read", "spec/folder")
    expected = {
        pk for pk in oracle.resources(USER, "read", "spec/doc") if folder_of[int(pk)] in folders
    }
    with materialize(scenario):
        for scope in (nullcontext, evaluator_scope):
            with scope(), CaptureQueriesContext(connection) as captured:
                found = set(
                    Doc.objects.with_actor(ACTOR)
                    .with_action("read")
                    .filter(folder__in=Folder.objects.with_actor(ACTOR).with_action("read"))
                    .values_list("pk", flat=True)
                )
            assert set(map(str, found)) == expected, (grant, scope)
            sql = captured[-1]["sql"]
            if connection.vendor != "postgresql":
                assert "MATERIALIZED" not in sql
                continue
            if app_settings.REBAC_ROW_SCOPE:
                # Lowered scopes keep their own inline structure.
                continue
            # Each scope membership selects from one materialized readable set,
            # built once per statement rather than once per outer row.
            fenced = set(re.findall(r'"(rebac_ids_[^"]+)" AS MATERIALIZED \(', sql))
            members = re.findall(
                r'"(spec_app_doc|U0)"\."id" IN \(SELECT "(rebac_ids_[^"]+)"\."pk" AS "pk" '
                r'FROM "\2" WHERE EXISTS\(SELECT \S+ AS "a" FROM "(rebac_fence_[^"]+)"',
                sql,
            )
            if grant == "type_wide" and scope is evaluator_scope:
                # The constant witness covers both reads: each is its fence
                # alone, with no readable set (CONS.covered-read-scope).
                assert not members and not fenced, (grant, scope)
                assert "rebac_relationship" not in sql, (grant, scope)
                continue
            assert sorted(alias for alias, _, _ in members) == ["U0", "spec_app_doc"], (
                grant,
                scope,
            )
            assert {name for _, name, _ in members} <= fenced, (grant, scope)
            # The policy fence filters each selection and stays one shared
            # definition of the statement, never a copy inside a scope set.
            fences = {fence for _, _, fence in members}
            assert len(fences) == 1, (grant, scope)
            assert sql.count(f'"{fences.pop()}" AS (') == 1, (grant, scope)


@pytest.mark.contract("SEM.gfk-multi-type", "SEM.union", "SEM.exclusion", "COST.same-shape-union")
@pytest.mark.parametrize(
    "expression",
    [
        "((alpha + beta) + poly->viewer)",
        "(universe - poly->viewer)",
        "(universe - ((alpha + beta) + poly->viewer))",
    ],
)
def test_polymorphic_arrow_beside_grouped_relations_and_under_exclusion(oracle_channel, expression):
    scenario = world(
        f"""
        definition auth/user {{}}
        definition spec/folder {{
            relation viewer: auth/user
        }}
        definition spec/doc {{
            relation viewer: auth/user
            relation universe: auth/user
            relation alpha: auth/user
            relation beta: auth/user
            relation poly: spec/folder | spec/doc // rebac:field={{"path":"generic_parent","generic":true}}
            permission read = {expression}
        }}
        """,
        [
            edge("spec/folder:1#viewer@auth/user:1"),
            edge("spec/doc:1#viewer@auth/user:1"),
            edge("spec/doc:4#alpha@auth/user:1"),
            edge("spec/doc:5#beta@auth/user:1"),
            *(edge(f"spec/doc:{pk}#universe@auth/user:1") for pk in range(1, 8)),
        ],
        [
            Row("spec/folder", "1"),
            Row("spec/doc", "1"),
            Row("spec/doc", "2", generic_parent=subject("spec/doc:1")),
            Row("spec/doc", "3", generic_parent=subject("spec/folder:1")),
            *(Row("spec/doc", str(pk)) for pk in range(4, 7)),
            Row("spec/doc", "7", generic_parent=subject("auth/user:1")),
        ],
        projected=[
            edge("spec/doc:2#poly@spec/doc:1"),
            edge("spec/doc:3#poly@spec/folder:1"),
        ],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope():
        for actor in (USER, subject("auth/user:2")):
            actor_ref = SubjectRef.of(actor.type, actor.id)
            wanted = oracle.resources(actor, "read", "spec/doc")
            actual, sql = observed_rows("read", actor_ref)
            assert actual == wanted
            assert backend().held_many(
                subject=actor_ref,
                actions=("read",),
                resource_type="spec/doc",
                ids=tuple(map(str, range(1, 8))),
            ) == {"read": wanted}
            for pk in map(str, range(1, 8)):
                assert library.decision(actor, "read", "spec/doc", pk) == oracle.decision(
                    actor, "read", "spec/doc", pk
                )
            if actor == USER and not app_settings.REBAC_ROW_SCOPE:
                assert relation_groups(sql) == (
                    [] if "alpha" not in expression else [("alpha", "beta")]
                )
                if " - " in expression:
                    assert "NOT IN" not in sql
                    assert len(re.findall(r"\bNOT\s*(?:\(\s*)*EXISTS\b", sql)) >= 2


@pytest.mark.contract(
    "SEM.gfk-multi-type",
    "SEM.arrow-to-relation",
    "COST.same-shape-union",
    "COST.distinct-id-sets",
    "COST.converted-id-set",
    "COST.scope-set-once",
)
def test_polymorphic_target_shares_id_set_and_fences_candidates_and_scope(oracle_channel):
    # Folder.editor is reached both through poly->editor and folder->read.
    # It must not disappear into the differently grouped (editor + reader).
    scenario = world(
        """
        definition auth/user {}
        definition spec/folder {
            relation editor: auth/user
            relation reader: auth/user
            permission read = (editor + reader)
        }
        definition spec/doc {
            relation editor: auth/user
            relation alpha: auth/user
            relation beta: auth/user
            relation folder: spec/folder // rebac:field=folder
            relation poly: spec/doc | spec/folder // rebac:field={"path":"generic_parent","generic":true}
            permission read = ((alpha + beta) + (poly->editor + folder->read))
        }
        """,
        [
            edge("spec/folder:1#editor@auth/user:1"),
            edge("spec/folder:2#reader@auth/user:1"),
            edge("spec/doc:1#editor@auth/user:1"),
            edge("spec/doc:4#alpha@auth/user:1"),
            edge("spec/doc:5#beta@auth/user:1"),
        ],
        [
            Row("spec/folder", "1"),
            Row("spec/folder", "2"),
            Row("spec/doc", "1"),
            Row("spec/doc", "2", generic_parent=subject("spec/doc:1")),
            Row("spec/doc", "3", generic_parent=subject("spec/folder:1")),
            Row("spec/doc", "4"),
            Row("spec/doc", "5"),
            Row("spec/doc", "6", folder="2"),
            Row("spec/doc", "7"),
        ],
        projected=[
            edge("spec/doc:2#poly@spec/doc:1"),
            edge("spec/doc:3#poly@spec/folder:1"),
            edge("spec/doc:6#folder@spec/folder:2"),
        ],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope():
        actual, sql = observed_rows("read")
        wanted = oracle.resources(USER, "read", "spec/doc")
        assert actual == wanted == {"2", "3", "4", "5", "6"}
        with CaptureQueriesContext(connection) as captured:
            assert backend().held_many(
                subject=ACTOR,
                actions=("read",),
                resource_type="spec/doc",
                ids=tuple(map(str, range(1, 8))),
            ) == {"read": wanted}
        for pk in map(str, range(1, 8)):
            assert library.decision(USER, "read", "spec/doc", pk) == oracle.decision(
                USER, "read", "spec/doc", pk
            )
        if not app_settings.REBAC_ROW_SCOPE:
            for statement in (sql, captured[-1]["sql"]):
                assert relation_groups(statement) == [("alpha", "beta")]
                # One editor lookup per target type; the folder's lookup is
                # shared between both paths, alongside reader and the group.
                assert len(re.findall(r""""relation"\s*=\s*'editor'""", statement)) == 2
                assert tuple_selects(statement) == 4
                if connection.vendor == "postgresql":
                    definitions = re.findall(
                        r'("rebac_ids_[^"]+") AS (MATERIALIZED )?\(', statement
                    )
                    # The candidate conversion, plus the scope read's own set.
                    assert sum(bool(fenced) for _, fenced in definitions) == (
                        2 if statement is sql else 1
                    )
                    shared = []
                    for name, fenced in definitions:
                        references = re.findall(
                            rf"\b(?:FROM|JOIN) {re.escape(name)}(?!\.)", statement
                        )
                        assert fenced or len(references) > 1
                        if not fenced:
                            shared.append(name)
                    assert shared  # the shared target survives single-use placement
