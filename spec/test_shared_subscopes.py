"""Shared permission subscopes observed through public decisions and statement capture."""

import re
from dataclasses import replace
from io import StringIO

import pytest
from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.db import connection
from django.db.models import Case, Exists, F, OuterRef, Subquery, Value, When
from django.test.utils import CaptureQueriesContext

from rebac import SubjectRef, app_settings, backend, share_id_sets
from rebac.backends import reset_backend
from rebac.models import SchemaOverride, SchemaPermission
from spec.app.models import Doc, Folder
from spec.scenarios.data import Row
from spec.scenarios.library import materialize
from spec.scenarios.review import FLAG, FUTURE, PAST, edge, subject, world
from spec.surfaces import library
from spec.surfaces.spicedb import SpiceDB
from spec.test_row_keys_shapes import compiler_for

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.spicedb]


@pytest.mark.contract("COST.correlated-membership", "SEM.exclusion")
def test_scoped_membership_inside_correlated_subquery(oracle_channel):
    scenario = world(
        """
        definition auth/user {}
        definition spec/folder {
            relation viewer: auth/user
            permission read = viewer
        }
        definition spec/doc {
            relation viewer: auth/user
            relation editor: auth/user
            relation blocked: auth/user
            permission read = (viewer + editor) - blocked
        }
        """,
        [
            *(
                edge(f"spec/folder:{folder}#viewer@auth/user:{actor}")
                for folder in (1, 2, 3)
                for actor in (1, 2)
            ),
            edge("spec/doc:1#viewer@auth/user:1"),
            edge("spec/doc:1#blocked@auth/user:1"),
            edge("spec/doc:2#editor@auth/user:1"),
            edge("spec/doc:3#viewer@auth/user:2"),
        ],
        [
            *(Row("spec/folder", str(folder)) for folder in (1, 2, 3)),
            Row("spec/doc", "1", folder="1"),
            Row("spec/doc", "2", folder="1"),
            Row("spec/doc", "3", folder="2"),
            Row("spec/doc", "4"),
        ],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope():
        for actor_id, expected in (
            ("1", [(1, 2), (2, None), (3, None)]),
            ("2", [(1, None), (2, 3), (3, None)]),
        ):
            actor = SubjectRef.of("auth/user", actor_id)
            readable = oracle.resources(subject(f"auth/user:{actor_id}"), "read", "spec/doc")
            assert readable == ({"2"} if actor_id == "1" else {"3"})
            with CaptureQueriesContext(connection) as captured:
                ordinary = set(Doc.objects.with_actor(actor).values_list("pk", flat=True))
            assert set(map(str, ordinary)) == readable
            assert 'COALESCE(("spec_app_doc"."id" IN ' not in captured[-1]["sql"]
            first = (
                Doc.objects.with_actor(actor)
                .filter(folder_id=OuterRef("pk"))
                .order_by("pk")
                .values("pk")[:1]
            )
            with CaptureQueriesContext(connection) as captured:
                actual = list(
                    Folder.objects.with_actor(actor)
                    .annotate(first_doc=Subquery(first))
                    .order_by("pk")
                    .values_list("pk", "first_doc")
                )
            assert actual == expected
            sql = captured[-1]["sql"]
            if connection.vendor == "postgresql" and not app_settings.REBAC_ROW_SCOPE:
                # The annotation is a genuinely correlated consumer subquery.
                # Row scope uses a different expression, with no scope membership.
                head = sql.split(' AS "first_doc"', 1)[0]
                projection = head[head.rindex('SELECT "spec_app_folder"."id"') :]
                annotation = projection[projection.index("(SELECT ") :]
                assert '"folder_id" = ("spec_app_folder"."id")' in annotation
                assert "EXISTS(SELECT" in annotation or "EXISTS (SELECT" in annotation
                assert "COALESCE(" in annotation
                # The permission now probes the candidate by its identity;
                # shared target memberships remain behind the Coalesce boundary.
                assert re.search(
                    r'"rebac_projected_resource_\d+"\."id" = \("[^"]+"\."id"\)',
                    annotation,
                )


_SLOTTED_DOC_READS = {
    "union": "permission read = viewer + folder->read",
    "nested-union": "permission edit = editor + folder->read\n    permission read = viewer + edit",
    "exclusion": "permission read = (viewer + editor + folder->read) - blocked",
    "recursion": "permission read = viewer + folder->read + parent->read",
}


@pytest.mark.contract(
    "COST.correlated-membership", "SEM.union", "SEM.exclusion", "SEM.arrow-to-relation"
)
@pytest.mark.parametrize("read", sorted(_SLOTTED_DOC_READS))
def test_slotted_reads_keep_their_union_to_the_slots(oracle_channel, read):
    folder_of = {pk: str(pk % 3) for pk in range(1, 41) if pk % 3}
    parent_of = {pk: str(pk - 7) for pk in range(8, 41, 3)}
    scenario = world(
        f"""
        definition auth/user {{}}
        definition spec/folder {{
            relation viewer: auth/user
            permission read = viewer
        }}
        definition spec/doc {{
            relation viewer: auth/user
            relation editor: auth/user
            relation blocked: auth/user
            relation folder: spec/folder // rebac:field=folder
            relation parent: spec/doc // rebac:field=parent
            {_SLOTTED_DOC_READS[read]}
        }}
        """,
        [
            edge("spec/folder:1#viewer@auth/user:1"),
            *(edge(f"spec/doc:{pk}#viewer@auth/user:1") for pk in range(2, 41, 5)),
            *(edge(f"spec/doc:{pk}#editor@auth/user:1") for pk in range(3, 41, 4)),
            *(edge(f"spec/doc:{pk}#blocked@auth/user:1") for pk in range(1, 41, 6)),
        ],
        [
            Row("spec/folder", "1"),
            Row("spec/folder", "2"),
            *(
                Row(
                    "spec/doc",
                    str(pk),
                    **({"folder": folder_of[pk]} if pk in folder_of else {}),
                    **({"parent": parent_of[pk]} if pk in parent_of else {}),
                )
                for pk in range(1, 41)
            ),
        ],
        projected=[
            *(edge(f"spec/doc:{pk}#folder@spec/folder:{f}") for pk, f in folder_of.items()),
            *(edge(f"spec/doc:{pk}#parent@spec/doc:{p}") for pk, p in parent_of.items()),
        ],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    readable = oracle.resources(subject("auth/user:1"), "read", "spec/doc")
    actor = SubjectRef.of("auth/user", "1")
    with materialize(scenario), library.observation_scope():
        # More literal identities than a probe takes: each read binds slots.
        for bound in (range(5, 25), range(30, 38), range(1, 41)):
            rows = Doc.objects.with_actor(actor).filter(pk__in=bound)
            with CaptureQueriesContext(connection) as captured:
                found = set(map(str, rows.values_list("pk", flat=True)))
            assert found == readable & set(map(str, bound)), bound
            if (
                connection.vendor != "postgresql"
                or app_settings.REBAC_ROW_SCOPE
                # Same-type recursion reads a recursive set, not a union of row ids.
                or read == "recursion"
            ):
                continue
            sql = captured[-1]["sql"]
            # The union of readable documents keeps only the slots, so the
            # planner bounds each arm instead of enumerating every readable
            # document, possibly once per slot.
            assert " UNION " in sql, sql
            first = bound.start
            assert re.search(rf'"U0"\."pk" IN \({first}, {first + 1}, [\d, ]+\)', sql), sql


@pytest.mark.contract("COST.correlated-membership")
def test_restricted_nested_scope_keeps_bare_membership_on_postgresql_18():
    scenario = world(
        """
        definition auth/user {}
        definition spec/doc {
            relation viewer: auth/user
            permission read = viewer
        }
        """,
        [edge("spec/doc:1#viewer@auth/user:1")],
        [Row("spec/doc", "1")],
    )
    wrapped = re.compile(r'COALESCE\(\("[^"]+"\."id" IN \(')
    with materialize(scenario), library.observation_scope():
        scoped = Doc.objects.with_actor(SubjectRef.of("auth/user", "1"))
        # A foreign-key list above the parent-probe limit and a plain column list.
        nested = [
            Doc._base_manager.filter(pk__in=restricted.values("pk"))
            for restricted in (scoped.filter(folder_id__in=range(1, 20)), scoped.filter(label="a"))
        ]
        correlated = Doc._base_manager.filter(
            Exists(scoped.filter(label="a", pk__gte=OuterRef("pk")))
        )
        # Build and read each statement on the native store first; the
        # PostgreSQL 18 compiler below only renders, it never connects.
        for rows in (*nested, correlated):
            list(rows)

        def rendered(rows):
            return rows.query.get_compiler(using="default").as_sql()[0]

        with compiler_for("postgresql", 180000):
            for rows in nested:
                assert not wrapped.search(rendered(rows))
            assert wrapped.search(rendered(correlated))


@pytest.mark.contract("COST.correlated-membership")
@pytest.mark.parametrize("shape", ["in", "distinct-count", "sliced-count"])
def test_uncorrelated_scoped_queries_keep_bare_membership(oracle_channel, shape):
    scenario = world(
        """
        definition auth/user {}
        definition spec/doc {
            relation viewer: auth/user
            permission read = viewer
        }
        """,
        [edge(f"spec/doc:{doc}#viewer@auth/user:1") for doc in (1, 3)],
        [Row("spec/doc", str(doc)) for doc in (1, 2, 3)],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    readable = oracle.resources(subject("auth/user:1"), "read", "spec/doc")
    assert readable == {"1", "3"}
    with materialize(scenario), library.observation_scope():
        scoped = Doc.objects.with_actor(SubjectRef.of("auth/user", "1")).order_by("pk")
        with CaptureQueriesContext(connection) as captured:
            if shape == "in":
                actual = set(
                    Doc._base_manager.filter(pk__in=scoped.values("pk")).values_list(
                        "pk", flat=True
                    )
                )
                assert set(map(str, actual)) == readable
            elif shape == "distinct-count":
                assert scoped.distinct().count() == len(readable)
            else:
                assert scoped[:1].count() == min(1, len(readable))
        sql = captured[-1]["sql"]
        assert "SELECT" in sql and (" IN (SELECT " in sql or " FROM (SELECT " in sql)
        assert not re.search(r'COALESCE\(\("[^\"]+"\."id" IN \(SELECT ', sql)


@pytest.mark.contract("COST.correlated-membership", "SEM.exclusion")
@pytest.mark.parametrize("identity", ["folder_id", "folder__doc__pk"])
def test_nullable_scope_membership_preserves_negation_and_projection(oracle_channel, identity):
    scenario = world(
        """
        definition auth/user {}
        definition spec/folder {
            relation viewer: auth/user
            relation banned: auth/user
            permission read = viewer - banned
        }
        definition spec/doc {}
        """,
        [
            edge("spec/folder:1#viewer@auth/user:1"),
            edge("spec/folder:2#viewer@auth/user:2"),
            edge("spec/folder:3#viewer@auth/user:1"),
            edge("spec/folder:3#banned@auth/user:1"),
        ],
        [
            *(Row("spec/folder", str(folder)) for folder in (1, 2, 3)),
            *(Row("spec/doc", str(doc), folder=str(doc)) for doc in (1, 2, 3)),
            *(Row("spec/doc", str(doc)) for doc in (4, 5, 6, 7)),
        ],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope():
        for actor_id in ("1", "2"):
            readable = oracle.resources(subject(f"auth/user:{actor_id}"), "read", "spec/folder")
            assert readable == {actor_id}
            hook = backend().permission_expression(
                model=Folder,
                subject=SubjectRef.of("auth/user", actor_id),
                action="read",
                using="default",
                identity=F(identity),
            )
            docs = Doc._base_manager.all()
            denied = {doc for doc in (1, 2, 3) if str(doc) not in readable}
            expected = {doc: None if doc > 3 else str(doc) in readable for doc in range(1, 8)}
            top = docs.exclude(hook)
            nested = docs.filter(pk__in=top.values("pk"))
            correlated = docs.filter(Exists(docs.filter(pk=OuterRef("pk")).exclude(hook)))
            for query in (top, nested, correlated):
                assert set(query.values_list("pk", flat=True)) == denied
            assert dict(docs.annotate(allowed=hook).values_list("pk", "allowed")) == expected
            with CaptureQueriesContext(connection) as captured:
                projected = dict(
                    docs.annotate(
                        allowed=Subquery(
                            docs.filter(pk=OuterRef("pk"))
                            .annotate(allowed=hook)
                            .values("allowed")[:1]
                        )
                    ).values_list("pk", "allowed")
                )
            assert projected == expected
            sql = captured[-1]["sql"]
            assert not re.search(r'COALESCE\(\("[^\"]+"\."(?:id|folder_id)" IN \(SELECT ', sql)
            if identity == "folder__doc__pk":
                # The operand is a non-null PK column made nullable by the join.
                assert 'LEFT OUTER JOIN "spec_app_doc"' in sql


def observed(permission, actor):
    with CaptureQueriesContext(connection) as captured:
        result = set(
            Doc.objects.with_actor(actor).with_action(permission).values_list("pk", flat=True)
        )
    return set(map(str, result)), captured[-1]["sql"]


def fixed_target_sets(sql):
    return re.findall(
        r'"(_*rebac_ids_[0-9a-f]+)" AS (?:MATERIALIZED )?'
        r'\(SELECT 1 AS "[^"]+" FROM "rebac_relationship(?:registry)?"',
        sql,
    )


def references(sql, name):
    return len(re.findall(rf'\b(?:FROM|JOIN) "{re.escape(name)}"(?!\.)', sql))


@pytest.mark.contract("COST.shared-subscopes", "SEM.field-forward", "SEM.intersection")
@pytest.mark.parametrize(("uses", "mixed_sides"), [(1, False), (2, False), (4, False), (2, True)])
def test_permission_target_is_defined_once(oracle_channel, uses, mixed_sides):
    scenario = world(
        """
        definition auth/user {}
        definition spec/folder {
            relation viewer: auth/user
            permission read = viewer
        }
        definition spec/doc {
            relation folder: spec/folder // rebac:field=folder
        """
        + "\n".join(f"relation mask_{i}: auth/user" for i in range(uses))
        + "\npermission read = ("
        + " + ".join(
            f"(mask_{i} & folder->read)" if mixed_sides and i else f"(folder->read & mask_{i})"
            for i in range(uses)
        )
        + ")\n}",
        [
            edge("spec/folder:1#viewer@auth/user:1"),
            *(edge(f"spec/doc:{i + 1}#mask_{i}@auth/user:1") for i in range(uses)),
        ],
        [
            Row("spec/folder", "1"),
            Row("spec/folder", "2"),
            *(Row("spec/doc", str(i + 1), folder="1") for i in range(uses)),
            Row("spec/doc", "9", folder="2"),
        ],
        projected=[
            *(edge(f"spec/doc:{i + 1}#folder@spec/folder:1") for i in range(uses)),
            edge("spec/doc:9#folder@spec/folder:2"),
        ],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    actor = SubjectRef.of("auth/user", "1")
    with materialize(scenario), library.observation_scope():
        result, sql = observed("read", actor)
        assert result == oracle.resources(subject("auth/user:1"), "read", "spec/doc")
        assert result == set(map(str, range(1, uses + 1)))
        if connection.vendor == "postgresql" and not app_settings.REBAC_ROW_SCOPE:
            # The target's model-row body occurs once. Its named projection is
            # shared only with multiple uses, beside W3's converted tuple set.
            assert sql.count('FROM "spec_app_folder"') == 1
            sets = re.findall(
                r'"(_*rebac_ids_[0-9a-f]+)" AS (?:MATERIALIZED )?'
                # The set's own FROM, not a folder body nested inside a
                # read's materialized scope set (COST.scope-set-once).
                r'\(SELECT [^()]*FROM "spec_app_folder"',
                sql,
            )
            assert len(sets) == (1 if uses > 1 else 0)
            if uses > 1:
                assert references(sql, sets[0]) == uses


def fixed_world():
    return world(
        FLAG
        + """
        definition auth/user {}
        definition spec/folder {
            relation viewer: auth/user | auth/user with flag
            permission view = viewer
        }
        definition spec/doc {
            relation viewer: auth/user
            relation first: spec/folder // rebac:const={"target_id":"99","filters":{"label":"doc-1"}}
            relation second: spec/folder // rebac:const={"target_id":"99","filters":{"label":"doc-2"}}
            permission single = first->view
            permission read = (first->view + second->view)
            permission excluded = (viewer - read)
            permission even = (viewer - (viewer - read))
        }
        """,
        [
            edge("spec/folder:99#viewer@auth/user:1", caveat="flag"),
            edge("spec/folder:99#viewer@auth/user:2"),
            *(edge(f"spec/doc:{i}#viewer@auth/user:1") for i in range(1, 4)),
            *(edge(f"spec/doc:{i}#viewer@auth/user:2") for i in range(1, 4)),
        ],
        [Row("spec/doc", str(i)) for i in range(1, 4)],
        projected=[
            edge("spec/doc:1#first@spec/folder:99"),
            edge("spec/doc:2#second@spec/folder:99"),
        ],
    )


@pytest.mark.contract(
    "COST.shared-subscopes", "SEM.const-filtered", "SEM.caveat-exclusion", "SEM.exclusion"
)
def test_fixed_target_keeps_bounds_and_tuple_only_identity(oracle_channel):
    scenario = fixed_world()
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope():
        for actor in (subject("auth/user:1"), subject("auth/user:2")):
            for permission in ("single", "read", "excluded", "even"):
                for context in (None, {"on": True}, {"on": False}):
                    for id_ in ("1", "2", "3"):
                        assert library.decision(
                            actor, permission, "spec/doc", id_, context
                        ) == oracle.decision(actor, permission, "spec/doc", id_, context)
                actual, sql = observed(permission, SubjectRef.of(actor.type, actor.id))
                assert actual == oracle.resources(actor, permission, "spec/doc")
                if (
                    connection.vendor == "postgresql"
                    and not app_settings.REBAC_ROW_SCOPE
                    and actor.id == "2"
                    and permission in ("single", "read")
                ):
                    # A constant target has no native identity projection, so
                    # this names only the new shared Boolean scope, if any.
                    sets = fixed_target_sets(sql)
                    assert len(sets) == (permission == "read")
                    if sets:
                        assert references(sql, sets[0]) == 2
                    assert (
                        sql.count('FROM "rebac_relationship"')
                        + sql.count('FROM "rebac_relationshipregistry"')
                        == 1
                    )


@pytest.mark.contract(
    "COST.shared-subscopes", "SEM.const-filtered", "SEM.caveat-exclusion", "SEM.exclusion"
)
def test_compound_fixed_target_keeps_caveated_exclusion_bounds(oracle_channel):
    original = fixed_world()
    scenario = replace(
        original,
        schema_text=original.zed.replace(
            "permission view = viewer",
            "relation blocker: auth/user | auth/user with flag\n"
            "permission view = (viewer - blocker)",
        ),
        facts=(*original.facts, edge("spec/folder:99#blocker@auth/user:2", caveat="flag")),
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope():
        for actor in (subject("auth/user:1"), subject("auth/user:2")):
            for permission in ("single", "read", "excluded", "even"):
                for context in (None, {"on": True}, {"on": False}):
                    for id_ in ("1", "2", "3"):
                        assert library.decision(
                            actor, permission, "spec/doc", id_, context
                        ) == oracle.decision(actor, permission, "spec/doc", id_, context)
                actual, _sql = observed(permission, SubjectRef.of(actor.type, actor.id))
                assert actual == oracle.resources(actor, permission, "spec/doc")


@pytest.mark.contract(
    "COST.shared-subscopes", "SURF.share-id-sets-same-rows", "ENF.with-actor-scopes"
)
@pytest.mark.parametrize("first_action", ["read", "single"])
def test_one_statement_never_reuses_another_actors_bound_scope(oracle_channel, first_action):
    scenario = fixed_world()
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope():
        predicates = {
            f"actor_{id_}": backend().queryset_filter(
                model=Doc,
                subject=SubjectRef.of("auth/user", id_),
                action=first_action if id_ == "1" else "read",
                using="default",
            )
            for id_ in ("1", "2")
        }
        for order in (tuple(predicates), tuple(reversed(predicates))):
            rows = share_id_sets(Doc._base_manager.all()).annotate(
                **{
                    name: Case(When(predicates[name], then=Value(True)), default=Value(False))
                    for name in order
                }
            )
            with CaptureQueriesContext(connection) as captured:
                actual = sorted(rows.values_list("pk", "actor_1", "actor_2"))
            assert actual == [
                (1, False, True),
                (2, False, True),
                (3, False, False),
            ]
            if connection.vendor == "postgresql" and not app_settings.REBAC_ROW_SCOPE:
                sql = captured[-1]["sql"]
                # Different parameter bindings still need separate bodies. A
                # nested shadow can retain the outer single-use definition.
                assert (
                    sql.count('FROM "rebac_relationship"')
                    + sql.count('FROM "rebac_relationshipregistry"')
                    == 2
                )
                sets = fixed_target_sets(sql)
                if first_action == "read":
                    assert len(sets) == 2
                    assert sum(references(sql, name) for name in set(sets)) == 4
                else:
                    assert 1 <= len(sets) <= 2
                    assert sum(references(sql, name) for name in set(sets)) == len(sets) + 1
        assert oracle.resources(subject("auth/user:1"), "read", "spec/doc") == set()
        assert oracle.resources(subject("auth/user:2"), "read", "spec/doc") == {"1", "2"}


@pytest.mark.contract("COST.shared-subscopes", "SEM.wildcard-concrete")
def test_actor_independent_target_shares_equal_bindings(oracle_channel):
    original = fixed_world()
    scenario = replace(
        original,
        schema_text=original.zed.replace(
            "relation viewer: auth/user | auth/user with flag", "relation viewer: auth/user:*"
        ),
        facts=(edge("spec/folder:99#viewer@auth/user:*"),),
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope():
        predicates = {
            f"actor_{id_}": backend().queryset_filter(
                model=Doc,
                subject=SubjectRef.of("auth/user", id_),
                action="read",
                using="default",
            )
            for id_ in ("1", "2")
        }
        rows = share_id_sets(Doc._base_manager.all()).annotate(
            **{
                name: Case(When(predicate, then=Value(True)), default=Value(False))
                for name, predicate in predicates.items()
            }
        )
        with CaptureQueriesContext(connection) as captured:
            actual = sorted(rows.values_list("pk", "actor_1", "actor_2"))
        assert actual == [(1, True, True), (2, True, True), (3, False, False)]
        for id_ in ("1", "2"):
            assert oracle.resources(subject(f"auth/user:{id_}"), "read", "spec/doc") == {"1", "2"}
        if connection.vendor == "postgresql" and not app_settings.REBAC_ROW_SCOPE:
            sql = captured[-1]["sql"]
            sets = fixed_target_sets(sql)
            assert len(sets) == 1
            # Both annotations also share the enclosing permission set.
            assert references(sql, sets[0]) == 2


@pytest.mark.contract(
    "WRITE.override-active-window", "WRITE.override-extend", "COST.shared-subscopes"
)
def test_shared_target_keeps_each_source_override_deadline(oracle_channel, tmp_path, monkeypatch):
    scenario = fixed_world()
    source = tmp_path / "permissions.zed"
    source.write_text(scenario.zed)
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    with materialize(scenario):
        call_command("rebac", "sync", stdout=StringIO(), stderr=StringIO())
        reset_backend()
        target = SchemaPermission.objects.get(definition__resource_type="spec/doc", name="single")
        override = SchemaOverride.objects.create(
            kind=SchemaOverride.KIND_EXTEND,
            target_ct=ContentType.objects.get_for_model(target),
            target_pk=target.pk,
            expression="second->view",
            reason="shared target with a separate source deadline",
            expires_at=FUTURE,
        )
        actor = SubjectRef.of("auth/user", "2")
        for deadline, action, expected in ((FUTURE, "read", {"1", "2"}), (PAST, "single", {"1"})):
            override.expires_at = deadline
            override.save()
            oracle = SpiceDB(oracle_channel)
            oracle.materialize(scenario)
            actual, _sql = observed("single", actor)
            assert (
                actual == oracle.resources(subject("auth/user:2"), action, "spec/doc") == expected
            )


@pytest.mark.contract("COST.shared-subscopes", "SEM.field-forward", "SEM.exclusion")
def test_target_at_both_polarities_is_one_definition(oracle_channel):
    scenario = world(
        """
        definition auth/user {}
        definition spec/folder {
            relation viewer: auth/user
            permission read = viewer
        }
        definition spec/doc {
            relation folder: spec/folder // rebac:field=folder
            relation mask: auth/user
            relation viewer: auth/user
            relation blocked: auth/user
            permission both = (mask & folder->read) + (viewer - (blocked - folder->read))
        }
        """,
        [
            edge("spec/folder:1#viewer@auth/user:1"),
            edge("spec/doc:1#mask@auth/user:1"),
            edge("spec/doc:2#viewer@auth/user:1"),
            edge("spec/doc:3#viewer@auth/user:1"),
            edge("spec/doc:2#blocked@auth/user:1"),
            edge("spec/doc:3#blocked@auth/user:1"),
        ],
        [
            Row("spec/folder", "1"),
            Row("spec/folder", "2"),
            Row("spec/doc", "1", folder="1"),
            Row("spec/doc", "2", folder="1"),
            Row("spec/doc", "3", folder="2"),
        ],
        projected=[
            edge("spec/doc:1#folder@spec/folder:1"),
            edge("spec/doc:2#folder@spec/folder:1"),
            edge("spec/doc:3#folder@spec/folder:2"),
        ],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope():
        actual, sql = observed("both", SubjectRef.of("auth/user", "1"))
        assert actual == oracle.resources(subject("auth/user:1"), "both", "spec/doc") == {"1", "2"}
        if connection.vendor == "postgresql" and not app_settings.REBAC_ROW_SCOPE:
            assert sql.count('FROM "spec_app_folder"') == 1
            sets = re.findall(
                r'"(_*rebac_ids_[0-9a-f]+)" AS (?:MATERIALIZED )?'
                # The set's own FROM, not a folder body nested inside a
                # read's materialized scope set (COST.scope-set-once).
                r'\(SELECT [^()]*FROM "spec_app_folder"',
                sql,
            )
            assert len(sets) == 1
            assert references(sql, sets[0]) == 2
