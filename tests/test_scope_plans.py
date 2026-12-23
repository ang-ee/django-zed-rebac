"""Selective and broad child reads, shared targets, and embedding plan budgets.

``make test-pg-scale`` runs alone. REBAC_SCALE_MESSAGES/PARTS control the size;
REBAC_SCALE_REPORT selects a persistent report directory; otherwise pytest's
``tmp_path`` holds the measured SQL, plans and JSON summaries.
"""

import json
import os
import re
from contextlib import nullcontext
from datetime import timedelta
from pathlib import Path
from statistics import median
from time import perf_counter

import pytest
from django.contrib.contenttypes.models import ContentType
from django.db import OperationalError, connection, transaction
from django.db.models import Count, Exists, F, OuterRef, Subquery
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from rebac import (
    MissingActorError,
    ObjectRef,
    RelationshipTuple,
    SubjectRef,
    evaluator_scope,
    system_context,
    to_object_ref,
)
from rebac.compile import ctes
from rebac.models import RebacResource, active_relationship_model
from rebac.models.generation import SchemaGeneration
from rebac.testing import install_schema
from rebac.types import CheckResult
from tests.scope_scale_limits import (
    assert_plan_identity,
    assert_query_identity,
    assert_rescan_failure,
    known_limitation,
)
from tests.testapp.models import Attachment, Folder, Post, ScopeMessage, ScopePart, ScopeThread

pytestmark = pytest.mark.django_db
ADMIN = SubjectRef.of("auth/user", "admin")
MEMBER = SubjectRef.of("auth/user", "member")
SCHEMA = """
definition auth/user {}
definition auth/group { relation member: auth/user | auth/group#member }
definition scope/role {
    relation direct: auth/user | auth/group#member
    relation includes: scope/role
    permission member = direct + includes->member
}
definition scope/thread {
    relation admin: scope/role // rebac:const=admin
    relation direct: auth/user
    relation group: auth/group#member
    permission read = (admin->member + direct) + group
}
definition scope/message {
    relation admin: scope/role // rebac:const=admin
    relation thread: scope/thread // rebac:field=thread
    relation direct: auth/user
    relation group: auth/group#member
    permission read = ((admin->member + direct) + group) + thread->read
}
definition scope/part {
    relation message: scope/message // rebac:field=message
    permission read = message->read
}
"""


@pytest.fixture(autouse=True)
def tuple_only_scale_subjects(settings):
    # This synthetic cost policy uses symbolic tuple-only actors/groups. Keep
    # Django's integer-key identities at different configured types, so these
    # fixtures obey canonical-ID validation without changing the measured wire
    # values (and invalidating the frozen SQL/parameter fingerprints).
    settings.REBAC_USER_TYPE = "scale/django_user"
    settings.REBAC_GROUP_TYPE = "scale/django_group"


def _shared_schema(schema):
    return schema.replace(
        "permission read = message->read",
        "permission read = message->read\npermission inspect = message->read",
    )


def _policy(*, shared=False):
    local = install_schema(_shared_schema(SCHEMA) if shared else SCHEMA)
    local.write_relationships(
        [
            RelationshipTuple(
                ObjectRef("scope/role", "admin"), "includes", SubjectRef.of("scope/role", "staff")
            ),
            RelationshipTuple(ObjectRef("scope/role", "staff"), "direct", ADMIN),
            RelationshipTuple(ObjectRef("auth/group", "inner"), "member", MEMBER),
            RelationshipTuple(
                ObjectRef("auth/group", "outer"),
                "member",
                SubjectRef.of("auth/group", "inner", "member"),
            ),
            RelationshipTuple(
                ObjectRef("scope/thread", "1"),
                "group",
                SubjectRef.of("auth/group", "outer", "member"),
            ),
            RelationshipTuple(ObjectRef("scope/message", "2"), "direct", MEMBER),
        ]
    )
    return local


def _queries(actor=ADMIN, *, embedded=False):
    rows = ScopePart.objects.with_actor(actor).filter(fragment_id__in=range(1, 105))
    if embedded:
        rows = rows.filter(Exists(ScopePart.objects.with_actor(actor).filter(pk=OuterRef("pk"))))
    return {
        "part_uses": rows.order_by()
        .values("fragment_id")
        .annotate(uses=Count("message_id", distinct=True))
        .order_by("fragment_id"),
        "listing": rows.order_by("id").values("id", "message_id")[:50],
    }


def test_postgres_single_use_placement_ignores_sqlite_copy_limits(monkeypatch):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL single-use placement")
    _policy()
    query = _queries(MEMBER)["listing"].scoped().query
    ordinary = query.sql_with_params()
    monkeypatch.setattr(ctes, "_CURSOR_CEILING", 0)
    monkeypatch.setattr(ctes, "_IN_PLACE_SIZE", 0)
    assert query.sql_with_params() == ordinary


def _nodes(node):
    yield node
    for child in node.get("Plans", ()):
        yield from _nodes(child)


def _stored_closure_fixture(storage, *, fanin=None, mapped=False):
    schema = """
        definition auth/user {}
        definition cost/group { relation member: auth/user | cost/group#member | cost/group }
        definition cost/folder { relation reader: cost/group#member }
        definition cost/doc {
            relation viewer: auth/user
            relation group: cost/group#member
            permission denied = group
            permission exclusion = viewer - group
        }
    """
    local = install_schema(schema.replace("cost/doc", "blog/post") if mapped else schema)
    count = 20_000
    facts = [
        ("cost/group", str(i // 10), "member", "cost/group", str(i), "member")
        for i in range(1, count)
    ]
    facts.extend(
        [
            ("cost/group", str(count - 1), "member", "auth/user", "member", ""),
            ("cost/doc", "one", "viewer", "auth/user", "member", ""),
            ("cost/doc", "one", "group", "cost/group", "300", "member"),
        ]
    )
    if fanin:
        path = []
        group = count - 1
        while True:
            path.append(str(group))
            if group == 0:
                break
            group //= 10
        facts.extend(
            (
                "cost/folder" if fanin == "relation" else "cost/group",
                f"noise{i}",
                "reader" if fanin == "relation" else "member",
                "cost/group",
                path[i % len(path)],
                "member" if fanin == "relation" else "",
            )
            for i in range(100_000)
        )
    if mapped:
        facts = [("blog/post", "1", *row[2:]) if row[0] == "cost/doc" else row for row in facts]
        Post._base_manager.bulk_create([Post(id=1, title="cost")])
    model = active_relationship_model()
    refs = (
        RebacResource.upsert_refs_bulk(
            sorted({(r[0], r[1]) for r in facts} | {(r[3], r[4]) for r in facts}),
            using="default",
        )
        if storage == "registry"
        else {}
    )
    rows = []
    for rt, rid, relation, st, sid, qualifier in facts:
        identity = (
            {"resource_fk_id": refs[(rt, rid)], "subject_fk_id": refs[(st, sid)]}
            if refs
            else {"resource_type": rt, "resource_id": rid, "subject_type": st, "subject_id": sid}
        )
        rows.append(model(**identity, relation=relation, optional_subject_relation=qualifier))
    model._base_manager.bulk_create(rows, batch_size=1000)
    _analyze()
    return local, count


@pytest.mark.parametrize("storage", ["denormalized", "registry"])
@pytest.mark.parametrize("action", ["denied", "exclusion"])
def test_stored_closure_recursive_step_plan(storage, action, settings, tmp_path):
    """A small reached frontier must probe edges, not rescan the component."""
    if connection.vendor not in {"postgresql", "sqlite"}:
        pytest.skip("PostgreSQL and SQLite recursive-step plan guards")
    settings.REBAC_LOCAL_BACKEND_STORAGE = storage
    local, count = _stored_closure_fixture(storage)
    statements = []

    def capture(execute, sql, params, many, context):
        if "WITH RECURSIVE" in sql and "rebac_sets" in sql:
            statements.append((sql, params))
        return execute(sql, params, many, context)

    with connection.execute_wrapper(capture):
        answer = local.check_access(
            subject=MEMBER, action=action, resource=ObjectRef("cost/doc", "one")
        )
    assert answer.result.value == ("NO_PERMISSION" if action == "denied" else "HAS_PERMISSION")
    assert statements, "the decision must exercise stored-set recursion"
    plans = []
    for sql, params in statements:
        with connection.cursor() as cursor:
            prefix = (
                "EXPLAIN (ANALYZE, FORMAT JSON) "
                if connection.vendor == "postgresql"
                else "EXPLAIN QUERY PLAN "
            )
            cursor.execute(prefix + sql, params)
            plans.append(
                cursor.fetchone()[0][0] if connection.vendor == "postgresql" else cursor.fetchall()
            )
    (tmp_path / f"{storage}-{action}-closure-plans.json").write_text(
        json.dumps(plans, indent=2) + "\n"
    )
    if connection.vendor == "postgresql":
        steps = [
            node["Plans"][1]
            for plan in plans
            for node in _nodes(plan["Plan"])
            if node.get("Node Type") == "Recursive Union"
        ]
        assert steps
        assert any(
            node.get("Node Type") == "WorkTable Scan" and node["Actual Loops"] > 1
            for step in steps
            for node in _nodes(step)
        )
        assert not [
            node
            for step in steps
            for node in _nodes(step)
            if node.get("Actual Loops", 0) > 1
            and node.get("Actual Rows", 0) + node.get("Rows Removed by Filter", 0) >= count // 2
        ], "recursive step rescans the edge component"
    else:
        guarded = 0
        for plan, (sql, _) in zip(plans, statements, strict=True):
            # Registry lower bounds retain the parent's typed wire plan; only
            # the native upper-bound frontier has this SQLite probe shape.
            if storage == "registry" and 'AS "resource_fk_id"' not in sql:
                continue
            guarded += 1
            _assert_sqlite_frontier(plan, sql)
        assert guarded, "the decision must exercise an indexed frontier"


def _sqlite_plan_nodes(plan):
    """Decode EQP's access records; keep parent IDs instead of rendering a plan.

    SQLite exposes the operation, target and index in the detail column rather
    than separate columns. Ignore predicate spelling and generated index names:
    assertions use the decoded access and the physical table's index inventory.
    """
    nodes = []
    for id_, parent, _, detail in plan:
        words = detail.split()
        operation = " ".join(words[:2]) if words[:2] == ["RECURSIVE", "STEP"] else words[0]
        index = re.search(r"\bINDEX (\S+)", detail.partition(" USING ")[2])
        nodes.append(
            {
                "id": id_,
                "parent": parent,
                "operation": operation,
                "target": words[1] if len(words) > 1 else None,
                "index": index[1] if index else None,
            }
        )
    return nodes


def _relationship_indexes():
    with connection.cursor() as cursor:
        constraints = connection.introspection.get_constraints(
            cursor, active_relationship_model()._meta.db_table
        )
    return {name for name, constraint in constraints.items() if constraint["index"]}


def _assert_sqlite_frontier(plan, sql):
    nodes = _sqlite_plan_nodes(plan)
    by_id = {node["id"]: node for node in nodes}
    steps = [node for node in nodes if node["operation"] == "RECURSIVE STEP"]
    assert steps
    edge_indexes = _relationship_indexes()
    for step in steps:
        owner = by_id[step["parent"]]
        assert owner["operation"] in {"CO-ROUTINE", "MATERIALIZE"}, owner
        children = [node for node in nodes if node["parent"] == step["id"]]
        scans = [node for node in children if node["operation"] == "SCAN"]
        # Only the reached work table is scanned. The edge table must use one
        # of its real indexes, not a broad automatic index built from a scan.
        assert len(scans) == 1 and scans[0]["target"] in _sqlite_table_targets(
            sql, owner["target"]
        ), children
        probes = [
            node
            for node in children
            if node["operation"] == "SEARCH" and node["index"] in edge_indexes
        ]
        assert probes, children
        assert children.index(scans[0]) < children.index(probes[0]), children


def _sqlite_table_targets(sql, table):
    """Resolve only table aliases in Django's emitted FROM/JOIN clauses."""
    targets = {table}
    quoted = re.escape(connection.ops.quote_name(table))
    for match in re.finditer(rf"\b(?:FROM|JOIN) {quoted}(?: (?:AS )?([\w\"]+))?", sql):
        alias = (match[1] or "").strip('"')
        if alias and alias not in {
            "WHERE",
            "INNER",
            "LEFT",
            "RIGHT",
            "CROSS",
            "ON",
            "ORDER",
            "GROUP",
            "LIMIT",
            "UNION",
        }:
            targets.add(alias)
    return targets


def _sqlite_edge_accesses(plan, sql, table):
    nodes = _sqlite_plan_nodes(plan)
    by_id = {node["id"]: node for node in nodes}
    targets = _sqlite_table_targets(sql, table)
    materialized = [node for node in nodes if node["operation"] in {"MATERIALIZE", "CO-ROUTINE"}]
    for node in nodes:
        if node["operation"] not in {"SCAN", "SEARCH"} or node["target"] not in targets:
            continue
        parent = by_id.get(node["parent"], {})
        # SQL aliases are local to a SELECT. SQLite can call both the physical
        # edge table inside a CTE and the CTE's small result outside it U0.
        # A result access is a sibling of its materializer; a recursive work
        # access is a child of that materializer's RECURSIVE STEP.
        owners = [
            cte
            for cte in materialized
            if cte["parent"] == node["parent"]
            or (parent.get("operation") == "RECURSIVE STEP" and parent["parent"] == cte["id"])
        ]
        if any(node["target"] in _sqlite_table_targets(sql, cte["target"]) for cte in owners):
            # A real edge index disambiguates a coincident alias. Automatic
            # indexes on a materialized result are not physical edge indexes.
            if node["index"] not in _relationship_indexes():
                continue
        yield node


@pytest.mark.parametrize("storage", ["denormalized", "registry"])
def test_stored_closure_avoids_full_edge_read(storage, settings, tmp_path, record_property):
    """A six-edge membership path must not read the unrelated 20,000-edge tree."""
    if connection.vendor not in {"postgresql", "sqlite"}:
        pytest.skip("PostgreSQL and SQLite full-edge-read plan guards")
    settings.REBAC_LOCAL_BACKEND_STORAGE = storage
    local, count = _stored_closure_fixture(storage)
    table = active_relationship_model()._meta.db_table
    statements = []

    def capture(execute, sql, params, many, context):
        # Capture every edge read, including a non-recursive preload before
        # the closure. A per-step guard alone misses a once-per-statement scan.
        if sql.startswith(("SELECT", "WITH")) and connection.ops.quote_name(table) in sql:
            statements.append((sql, params))
        return execute(sql, params, many, context)

    with connection.execute_wrapper(capture):
        answer = local.check_access(
            subject=MEMBER, action="exclusion", resource=ObjectRef("cost/doc", "one")
        )
    assert answer.result.value == "HAS_PERMISSION"
    assert statements
    plans = []
    for sql, params in statements:
        with connection.cursor() as cursor:
            prefix = (
                "EXPLAIN (ANALYZE, FORMAT JSON) "
                if connection.vendor == "postgresql"
                else "EXPLAIN QUERY PLAN "
            )
            cursor.execute(prefix + sql, params)
            plans.append(
                cursor.fetchone()[0][0] if connection.vendor == "postgresql" else cursor.fetchall()
            )
    (tmp_path / f"{storage}-full-edge-plans.json").write_text(json.dumps(plans, indent=2) + "\n")
    if connection.vendor == "postgresql":
        reads = [
            node
            for plan in plans
            for node in _nodes(plan["Plan"])
            if node.get("Relation Name") == table
        ]
        assert reads
        assert not [node for node in reads if node["Node Type"] == "Seq Scan"], reads
        visits = sum(
            (
                node["Actual Rows"]
                + node.get("Rows Removed by Filter", 0)
                + node.get("Rows Removed by Index Recheck", 0)
            )
            * node["Actual Loops"]
            for node in reads
        )
        # A generous edge-work bound, still far below even one full traversal.
        assert visits < count // 100, reads
        record_property("edge_rows_visited", visits)
    else:
        reads = [
            node
            for plan, (sql, _) in zip(plans, statements, strict=True)
            for node in _sqlite_edge_accesses(plan, sql, table)
        ]
        assert reads
        assert all(node["operation"] == "SEARCH" for node in reads), reads
        record_property("edge_accesses", reads)


def test_registry_listing_recursive_step_plan(settings, tmp_path):
    """Embedding must not replace the frontier probe with a broad automatic index."""
    if connection.vendor != "sqlite":
        pytest.skip("SQLite registry embedded recursive-step plan guard")
    settings.REBAC_LOCAL_BACKEND_STORAGE = "registry"
    _stored_closure_fixture("registry", mapped=True)
    rows = Post.objects.with_actor(MEMBER).with_action("exclusion").values_list("pk", flat=True)
    assert list(rows) == [1]
    sql, params = rows.query.get_compiler(using="default").as_sql()
    with connection.cursor() as cursor:
        cursor.execute("EXPLAIN QUERY PLAN " + sql, params)
        plan = cursor.fetchall()
    (tmp_path / "registry-listing-closure-plan.json").write_text(json.dumps(plan, indent=2) + "\n")
    _assert_sqlite_frontier(plan, sql)


@pytest.mark.parametrize("fanin", ["relation", "subject_relation"])
def test_registry_closure_fanin_probes_eligible_edges(fanin, settings, tmp_path):
    """Unrelated grants naming reached groups must not be read at every hop."""
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL registry fan-in plan guard")
    settings.REBAC_LOCAL_BACKEND_STORAGE = "registry"
    local, _ = _stored_closure_fixture("registry", fanin=fanin)
    statements = []

    def capture(execute, sql, params, many, context):
        if "WITH RECURSIVE" in sql and "rebac_sets" in sql:
            statements.append((sql, params))
        return execute(sql, params, many, context)

    with connection.execute_wrapper(capture):
        answer = local.check_access(
            subject=MEMBER, action="exclusion", resource=ObjectRef("cost/doc", "one")
        )
    assert answer.result.value == "HAS_PERMISSION"
    assert statements
    plans = []
    for sql, params in statements:
        with connection.cursor() as cursor:
            cursor.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, params)
            plans.append(cursor.fetchone()[0][0])
    (tmp_path / f"fanin-{fanin}-plans.json").write_text(json.dumps(plans, indent=2) + "\n")
    steps = [
        node["Plans"][1]
        for plan in plans
        for node in _nodes(plan["Plan"])
        if node.get("Node Type") == "Recursive Union"
    ]
    assert steps
    for step in steps:
        hops = sum(
            node["Actual Rows"] * node["Actual Loops"]
            for node in _nodes(step)
            if node.get("Node Type") == "WorkTable Scan"
        )
        assert hops > 1, "the guard must follow the groups named by the unrelated grants"
        visits = sum(
            (node["Actual Rows"] + node.get("Rows Removed by Filter", 0)) * node["Actual Loops"]
            for node in _nodes(step)
            if node.get("Relation Name")
        )
        assert visits <= hops * 10, "recursive probes read and discard unrelated incoming grants"


@pytest.mark.django_db(transaction=True)
def test_empty_registry_closure_bounds_index_probes(settings, tmp_path):
    """Small estimates must not multiply index probes ahead of an empty closure."""
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL registry identity-join plan guard")
    settings.REBAC_LOCAL_BACKEND_STORAGE = "registry"
    local = install_schema("""
        caveat flag(on bool, n int) { on && n >= -1 }
        definition auth/user {}
        definition cost/group {
            relation member: auth/user | cost/group#member with flag
        }
        definition cost/doc {
            relation reader: cost/group#member | auth/user with flag
            permission read = reader
        }
    """)
    # Keep the empty-table estimates through the load. An analyzed large
    # component alone misses the identity product this guard protects against.
    _analyze()
    count = 2_000
    local.write_relationships(
        [
            RelationshipTuple(
                ObjectRef("cost/group", "root"),
                "member",
                SubjectRef.of("cost/group", f"g{i}", "member"),
                caveat_name="flag",
                caveat_context={"n": i},
            )
            for i in range(count)
        ]
        + [
            RelationshipTuple(
                ObjectRef("cost/doc", "one"),
                "reader",
                SubjectRef.of("cost/group", "root", "member"),
            ),
            RelationshipTuple(
                ObjectRef("cost/doc", "one"),
                "reader",
                MEMBER,
                caveat_name="flag",
                caveat_context={"n": -1},
            ),
        ]
    )
    statements = []

    def capture(execute, sql, params, many, context):
        if "WITH RECURSIVE" in sql and "rebac_sets" in sql:
            statements.append((sql, params))
        return execute(sql, params, many, context)

    # A regressed plan used to keep CI busy for over ten minutes. The local
    # timeout bounds both the decision and its diagnostic execution, and rolls
    # back with this transaction without changing later tests' connections.
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL statement_timeout = '5s'")
        with connection.execute_wrapper(capture):
            answer = local.check_access(
                subject=MEMBER, action="read", resource=ObjectRef("cost/doc", "one")
            )
        assert (answer.result.value, answer.conditional_on) == ("CONDITIONAL_PERMISSION", ("on",))
        plans = []
        for sql, params in statements:
            with connection.cursor() as cursor:
                cursor.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, params)
                plans.append(cursor.fetchone()[0][0])
    (tmp_path / "empty-registry-closure-plans.json").write_text(json.dumps(plans, indent=2) + "\n")
    steps = [
        node["Plans"][1]
        for plan in plans
        for node in _nodes(plan["Plan"])
        if node.get("Node Type") == "Recursive Union"
    ]
    assert steps
    assert all(
        node["Actual Rows"] == 0
        for step in steps
        for node in _nodes(step)
        if node.get("Node Type") == "WorkTable Scan"
    )
    assert not [
        node
        for step in steps
        for node in _nodes(step)
        if node.get("Relation Name") and node["Actual Loops"] > count * 4
    ], "recursive step repeats index probes for registry identity combinations"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("analyzed", [False, True], ids=["cold", "analyzed"])
def test_deep_registry_upper_bound_probes_frontier(analyzed, settings, tmp_path):
    """A deep conditional chain must do bounded indexed work for each hop."""
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL registry deep-chain plan guard")
    settings.REBAC_LOCAL_BACKEND_STORAGE = "registry"
    local = install_schema("""
        caveat flag(on bool) { on }
        definition auth/user {}
        definition cost/group {
            relation member: auth/user with flag | cost/group#member
        }
    """)
    _analyze()
    count = 3_000
    local.write_relationships(
        [
            RelationshipTuple(
                ObjectRef("cost/group", str(i)),
                "member",
                SubjectRef.of("cost/group", str(i + 1), "member"),
            )
            for i in range(count - 1)
        ]
        + [
            RelationshipTuple(
                ObjectRef("cost/group", str(count - 1)),
                "member",
                MEMBER,
                caveat_name="flag",
            )
        ]
    )
    if analyzed:
        _analyze()
    statements = []
    plans = []
    output = tmp_path / "deep-registry-upper-plans.json"

    def inputs(node):
        # Inspect the recursive join's driving inputs, excluding any auxiliary
        # subplans a future implementation may use to validate reached edges.
        children = [
            child
            for child in node.get("Plans", ())
            if child.get("Parent Relationship") not in {"SubPlan", "InitPlan"}
        ]
        if children:
            for child in children:
                yield from inputs(child)
        else:
            yield node

    def upper_unions(plan):
        # A decision can embed lower and upper closures in the same statement.
        # Only the registry upper bound carries the native resource key.
        return [
            node
            for node in _nodes(plan["Plan"])
            if node.get("Node Type") == "Recursive Union"
            and any(
                work.get("Node Type") == "WorkTable Scan"
                and any("resource_fk_id" in column for column in work.get("Output", ()))
                for work in _nodes(node["Plans"][1])
            )
        ]

    def upper_steps(plan):
        return [node["Plans"][1] for node in upper_unions(plan)]

    def capture(execute, sql, params, many, context):
        if sql.startswith("WITH RECURSIVE") and 'AS "resource_fk_id"' in sql:
            # Inspect before executing: a bad join order on this fixture can
            # otherwise keep the statement running for more than ten minutes.
            with connection.cursor() as cursor:
                cursor.execute("EXPLAIN (VERBOSE, FORMAT JSON) " + sql, params)
                plan = cursor.fetchone()[0][0]
            plans.append(plan)
            output.write_text(json.dumps(plans, indent=2) + "\n")
            steps = upper_steps(plan)
            assert steps
            for step in steps:
                first = next(inputs(step))
                assert first["Node Type"] == "WorkTable Scan", (
                    "recursive step scans edges before the frontier",
                    step,
                )
                alias = first["Alias"]
                assert any(
                    f'"{alias}".' in node.get("Index Cond", "")
                    or f"{alias}." in node.get("Index Cond", "")
                    for node in _nodes(step)
                ), "recursive frontier must drive an index lookup"
            statements.append((sql, params))
        return execute(sql, params, many, context)

    with connection.execute_wrapper(capture):
        answer = local.check_access(
            subject=MEMBER, action="member", resource=ObjectRef("cost/group", "0")
        )
    assert answer == CheckResult.conditional(["on"])
    assert statements
    for sql, params in statements:
        with connection.cursor() as cursor:
            cursor.execute("EXPLAIN (ANALYZE, VERBOSE, FORMAT JSON) " + sql, params)
            plans.append(cursor.fetchone()[0][0])
    output.write_text(json.dumps(plans, indent=2) + "\n")
    steps = [step for plan in plans for step in upper_steps(plan) if "Actual Loops" in step]
    assert any(node.get("Actual Rows") == count for plan in plans for node in upper_unions(plan)), (
        "the closure must return the entire chain, including its seed"
    )
    # One seed plus count - 1 entering edges reaches the root. A single-use
    # point scope may stop there without requesting a final empty iteration.
    assert any(
        node.get("Node Type") == "WorkTable Scan" and node["Actual Loops"] >= count - 1
        for step in steps
        for node in _nodes(step)
    ), "the guard must traverse the entire deep upper-bound chain"
    for step in steps:
        visits = sum(
            (node["Actual Rows"] + node.get("Rows Removed by Filter", 0)) * node["Actual Loops"]
            for node in _nodes(step)
            if node.get("Relation Name")
        )
        assert visits <= count * 10, "recursive edge/identity work grows faster than the chain"


def _analyze():
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            for model in (
                ScopeThread,
                ScopeMessage,
                ScopePart,
                active_relationship_model(),
                RebacResource,
                SchemaGeneration,
            ):
                cursor.execute(f"ANALYZE {connection.ops.quote_name(model._meta.db_table)}")


def _scope_read_cost_fixture(messages=16_000, parts=112_000, *, sparse=False):
    """Shared row unions, with a seven-row parent selection over a large child table."""
    schema = """
        definition auth/user {}
        definition scope/thread {
            relation first: auth/user // rebac:const={"target_id":"member","filters":{"label":"first"}}
            relation second: auth/user // rebac:const={"target_id":"member","filters":{"label":"second"}}
            permission read = first
            permission inspect = second
        }
        definition scope/message {
            relation thread: scope/thread // rebac:field=thread
            permission read = (thread->read + thread->inspect)
        }
        definition scope/part {
            relation message: scope/message // rebac:field=message
            relation thread: scope/thread // rebac:field=message__thread
            permission read = (message->read + thread->inspect)
        }
        definition blog/post { permission read = authenticated }
        definition test/attachment {
            relation parent: scope/message | blog/post // rebac:field={"path":"target","generic":true}
            permission read = parent->read
        }
    """
    if sparse:
        schema = schema.replace(
            "permission read = (thread->read + thread->inspect)",
            "relation viewer: auth/user\n"
            "permission read = ((thread->read + thread->inspect) + viewer)",
        )
    local = install_schema(schema)
    ScopeThread._base_manager.bulk_create(
        [ScopeThread(id=n, label="first" if n % 2 else "second") for n in range(1, messages + 1)],
        batch_size=1000,
    )
    ScopeMessage._base_manager.bulk_create(
        [ScopeMessage(id=n, thread_id=n) for n in range(1, messages + 1)], batch_size=1000
    )
    ScopePart._base_manager.bulk_create(
        [
            ScopePart(id=n, message_id=1 + (n - 1) % messages, fragment_id=n)
            for n in range(1, parts + 1)
        ],
        batch_size=1000,
    )
    content_type = ContentType.objects.get_for_model(ScopeMessage)
    ContentType.objects.get_for_model(Post)
    # Match a broad installed-model catalogue. Analyze it explicitly: otherwise
    # autovacuum can change the generic-arm estimate midway through paired runs.
    ContentType.objects.bulk_create(
        [
            ContentType(app_label="scope_cost", model=f"unused{n}")
            for n in range(max(0, 170 - ContentType.objects.count()))
        ]
    )
    Attachment._base_manager.bulk_create(
        [Attachment(id=n, content_type=content_type, object_id=n) for n in range(1, messages + 1)],
        batch_size=1000,
    )
    if sparse:
        local.write_relationships(
            [
                RelationshipTuple(
                    ObjectRef("scope/message", str(n)), "viewer", SubjectRef.of("auth/user", "few")
                )
                for n in range(500, messages, 800)
            ]
        )
    _analyze()
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute(f"ANALYZE {connection.ops.quote_name(Attachment._meta.db_table)}")
            cursor.execute(f"ANALYZE {connection.ops.quote_name(ContentType._meta.db_table)}")
    return local


def _scope_read_cost_queries():
    """A repeated list/count scope, a selective child read and its correlated embedding."""
    admitted = Attachment.objects.with_actor(MEMBER).filter(object_id__in=range(1, 2786))
    root = Attachment.objects.with_actor(MEMBER).filter(pk__in=admitted.values("pk"))
    children = ScopePart.objects.with_actor(MEMBER).filter(message_id__in=range(1, 8))
    count = (
        ScopePart.objects.with_actor(MEMBER)
        .filter(message_id=OuterRef("pk"))
        .order_by()
        .values("message_id")
        .annotate(total=Count("pk"))
        .values("total")
    )
    return {
        "root_list": root.order_by("pk").values("pk")[:50],
        "root_count": root,
        "prefetch": children.order_by("pk").values("pk"),
        "nested_prefetch": ScopeMessage.objects.with_actor(MEMBER)
        .filter(pk__in=range(1, 8))
        .annotate(total=Subquery(count))
        .order_by("pk")
        .values("pk", "total"),
    }


@pytest.mark.scale
def test_restricted_scope_read_cost(settings, tmp_path):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL candidate and shared-set plans")
    settings.REBAC_LOCAL_BACKEND_STORAGE = "denormalized"
    _scope_read_cost_fixture()
    for name, rows in _scope_read_cost_queries().items():
        # The count has the same admission predicate; explain its identity projection.
        plan = json.loads(rows.explain(analyze=True, buffers=True, format="json"))[0]
        (tmp_path / f"{name}.json").write_text(json.dumps(plan, indent=2) + "\n")
        nodes = list(_nodes(plan["Plan"]))
        scans = [node for node in nodes if node["Node Type"] == "CTE Scan"]
        assert all(node["Actual Loops"] <= 1 for node in scans), scans
        if name in {"prefetch", "nested_prefetch"}:
            part_visits = sum(
                (node["Actual Rows"] + node.get("Rows Removed by Filter", 0)) * node["Actual Loops"]
                for node in nodes
                if node.get("Relation Name") == ScopePart._meta.db_table
            )
            assert part_visits < 1000, part_visits
            probes = [
                node
                for node in nodes
                if node.get("Relation Name") == ScopePart._meta.db_table
                and node.get("Alias", "").startswith("rebac_projected_resource_")
            ]
            assert len(probes) == 1 and probes[0]["Actual Loops"] == 49, probes
        if name == "root_count":
            assert rows.count() == 2785
        else:
            found = list(rows)
            assert len(found) == {"root_list": 50, "prefetch": 49, "nested_prefetch": 7}[name]
            if name == "nested_prefetch":
                assert all(row["total"] == 7 for row in found)


@pytest.mark.scale
def test_top_level_scope_above_hash_memory(settings, tmp_path):
    """The base semi-join remains available when a readable set cannot be hashed."""
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL hash memory and semi-joins")
    settings.REBAC_LOCAL_BACKEND_STORAGE = "denormalized"
    _scope_read_cost_fixture()
    rows = ScopePart.objects.with_actor(MEMBER).filter(message_id__in=range(1, 258))
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL work_mem = '64kB'")
        cursor.execute("SET LOCAL jit = on")
        cursor.execute("SET LOCAL statement_timeout = '10s'")
        plan = json.loads(rows.explain(analyze=True, buffers=True, format="json"))[0]
        (tmp_path / "above-hash-memory.json").write_text(json.dumps(plan, indent=2) + "\n")
        nodes = list(_nodes(plan["Plan"]))
        # The old wrapper produced Materialize SubPlan loops=1799. A top-level
        # semi-join reads the set once, even if its hash/sort must spill.
        assert not [
            node
            for node in nodes
            if node.get("Parent Relationship") == "SubPlan" and node["Actual Loops"] > 1
        ], nodes
        assert any(node.get("Join Type") in {"Semi", "Inner"} for node in nodes)
        assert rows.count() == 1799


@pytest.mark.scale
def test_restricted_nested_scope_above_hash_memory(settings, tmp_path):
    """An uncorrelated nested scope keeps its semi-join, whatever restricts it."""
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL hash memory and semi-joins")
    settings.REBAC_LOCAL_BACKEND_STORAGE = "denormalized"
    _scope_read_cost_fixture()
    parts = ScopePart.objects.with_actor(MEMBER)
    # A foreign-key list above the parent-probe limit and a plain column list.
    for name, restricted in (
        ("foreign-key", parts.filter(message_id__in=range(1, 2786))),
        ("column", parts.filter(fragment_id__in=range(1, 20_000))),
    ):
        rows = parts.filter(pk__in=restricted.values("pk"))
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL work_mem = '64kB'")
            cursor.execute("SET LOCAL statement_timeout = '10s'")
            with CaptureQueriesContext(connection) as captured:
                plan = json.loads(rows.explain(analyze=True, buffers=True, format="json"))[0]
            sql = captured[-1]["sql"]
            assert not re.search(r'COALESCE\(\("[^"]+"\."id" IN \(', sql), sql
            (tmp_path / f"nested-{name}.json").write_text(json.dumps(plan, indent=2) + "\n")
            # PostgreSQL 18 cannot hash the 112,000 readable ids in 64kB. A
            # COALESCE-wrapped membership became a plain SubPlan that rescanned
            # them once per candidate row and exceeded the timeout.
            assert not [
                node
                for node in _nodes(plan["Plan"])
                if node.get("Parent Relationship") == "SubPlan" and node["Actual Loops"] > 1
            ]
            assert rows.count() == {"foreign-key": 19_495, "column": 19_999}[name]


@pytest.mark.scale
def test_scope_probe_trigger_and_default_jit(settings, tmp_path):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL bounded candidate probes")
    settings.REBAC_LOCAL_BACKEND_STORAGE = "denormalized"
    _scope_read_cost_fixture(sparse=True)
    content_type = ContentType.objects.get_for_model(ScopeMessage)
    for actor in (MEMBER, SubjectRef.of("auth/user", "few")):
        attachments = Attachment.objects.with_actor(actor)
        messages = ScopeMessage.objects.with_actor(actor)
        parts = ScopePart.objects.with_actor(actor)
        ordinary = (
            attachments.filter(label=""),
            attachments.filter(content_type_id=content_type.pk),
            attachments.filter(content_type_id__in=[content_type.pk]),
            attachments.filter(object_id=F("pk")),
            parts.filter(fragment_id=F("message__thread_id")),
            parts.filter(fragment_id__in=range(1, 5)),
            parts.filter(message_id__in=range(1, 10)),
            messages.filter(pk__in=range(1, 6)),
            messages.filter(pk__in=range(1, 257)),
        )
        for rows in ordinary:
            sql, _params = rows.scoped().query.sql_with_params()
            assert "rebac_projected_resource_" not in sql, sql
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL jit = on")
            selected = messages.filter(pk__in=range(1, 5))
            sql, _params = selected.scoped().query.sql_with_params()
            assert "rebac_projected_resource_" in sql
            plan = json.loads(selected.explain(analyze=True, buffers=True, format="json"))[0]
            (tmp_path / f"identity-limit-{actor.subject_id}.json").write_text(
                json.dumps(plan, indent=2) + "\n"
            )
            assert "JIT" not in plan, plan.get("JIT")
            assert selected.count() == (4 if actor == MEMBER else 0)


@pytest.mark.scale
def test_recursive_scope_probe_default_jit_limit(settings, tmp_path):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL recursive candidate cost")
    settings.REBAC_LOCAL_BACKEND_STORAGE = "denormalized"
    local = install_schema("""
        definition auth/user {}
        definition blog/folder {
            relation viewer: auth/user
            relation grand: blog/folder // rebac:field=parent__parent
            permission read = (viewer + grand->read)
        }
    """)
    folders = [
        Folder(id=n, name="f", parent_id=None if (n - 1) % 10 == 0 else n - 1)
        for n in range(1, 20_001)
    ]
    with system_context(reason="recursive scope cost fixture"):
        Folder._base_manager.bulk_create([row for row in folders if row.parent_id is None])
        Folder._base_manager.bulk_create([row for row in folders if row.parent_id is not None])
        local.write_relationships(
            [
                RelationshipTuple(ObjectRef("blog/folder", str(n)), "viewer", MEMBER)
                for n in range(1, 20_001, 50)
            ]
        )
    _analyze()
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(f"ANALYZE {connection.ops.quote_name(Folder._meta.db_table)}")
        cursor.execute("SET LOCAL jit = on")
        rows = Folder.objects.with_actor(MEMBER)
        for name, selected, probe in (
            ("limit", rows.filter(pk__in=range(1, 5)), True),
            ("above", rows.filter(pk__in=range(1, 6)), False),
            ("256", rows.filter(pk__in=range(1, 257)), False),
            ("name", rows.filter(name="f"), False),
            ("boolean", rows.filter(is_active=True), False),
        ):
            sql, _params = selected.scoped().query.sql_with_params()
            assert ("rebac_projected_resource_" in sql) is probe
            plan = json.loads(selected.explain(analyze=True, buffers=True, format="json"))[0]
            (tmp_path / f"recursive-{name}.json").write_text(json.dumps(plan, indent=2) + "\n")
            assert "JIT" not in plan, plan.get("JIT")


@pytest.mark.parametrize("storage", ["denormalized", "registry"])
@pytest.mark.parametrize("shared", [False, True])
def test_selective_child_scope_plan(storage, shared, settings):
    settings.REBAC_LOCAL_BACKEND_STORAGE = storage
    _policy(shared=shared)
    ScopeThread._base_manager.bulk_create([ScopeThread(id=1)])
    ScopeMessage._base_manager.bulk_create([ScopeMessage(id=n, thread_id=1) for n in range(1, 206)])
    ScopePart._base_manager.bulk_create(
        [ScopePart(message_id=n, fragment_id=n) for n in range(1, 206)]
    )
    _analyze()
    rows = _queries()["part_uses"].scoped()
    assert list(rows) == [{"fragment_id": n, "uses": 1} for n in range(1, 105)]


def _small_rows():
    ScopeThread._base_manager.bulk_create([ScopeThread(id=1)])
    ScopeMessage._base_manager.bulk_create([ScopeMessage(id=n, thread_id=1) for n in range(1, 4)])
    return ScopePart._base_manager.bulk_create(
        [ScopePart(message_id=n, fragment_id=n) for n in range(1, 4)]
    )


@pytest.mark.parametrize("storage", ["denormalized", "registry"])
@pytest.mark.parametrize("depth", [0, 1, 2])
def test_shared_field_target_keeps_its_caller_alias(storage, depth, settings):
    """An embedded recursive field arrow still names the enclosing row."""
    settings.REBAC_LOCAL_BACKEND_STORAGE = storage
    local = install_schema("""
        definition auth/user {}
        definition blog/folder {
            relation parent: blog/folder // rebac:field=parent
            relation viewer: auth/user
            permission local = viewer
            permission read = parent->read + parent->local
            permission inspect = parent->local
        }
    """)
    local.write_relationships(
        [
            RelationshipTuple(ObjectRef("blog/folder", "1"), "viewer", MEMBER),
        ]
    )
    Folder._base_manager.bulk_create(
        [
            Folder(id=1),
            Folder(id=2, parent_id=1),
            Folder(id=3, parent_id=2),
            Folder(id=4),
        ]
    )
    rows = Folder.objects.with_actor(MEMBER).scoped()
    for _ in range(depth):
        rows = Folder._base_manager.filter(Exists(rows.filter(pk=OuterRef("pk"))))
    assert list(rows.order_by("pk").values_list("pk", flat=True)) == [2, 3]


@pytest.mark.parametrize("storage", ["denormalized", "registry"])
@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize(
    "expression,expected",
    [
        ("admin->member + blocked", [1, 2, 3]),
        ("admin->member - blocked", [1, 3]),
        ("admin->member & approved", [1, 2]),
        ("(admin->member - blocked) & approved", [1]),
    ],
)
def test_universal_arm_algebra_keeps_conditional_bans(
    storage, shared, expression, expected, settings
):
    settings.REBAC_LOCAL_BACKEND_STORAGE = storage
    text = SCHEMA.replace(
        "permission read = ((admin->member + direct) + group) + thread->read",
        "relation blocked: auth/user | auth/user with enabled with expiration\n"
        "relation approved: auth/user:*\npermission read = " + expression,
    )
    local = install_schema(
        "use expiration\ncaveat enabled(ok bool) { ok }\n"
        + (_shared_schema(text) if shared else text)
    )
    parts = _small_rows()
    local.write_relationships(
        [
            RelationshipTuple(ObjectRef("scope/role", "admin"), "direct", ADMIN),
            RelationshipTuple(
                ObjectRef("scope/message", "2"), "blocked", ADMIN, caveat_name="enabled"
            ),
            RelationshipTuple(
                ObjectRef("scope/message", "3"),
                "blocked",
                ADMIN,
                expires_at=timezone.now() - timedelta(seconds=1),
            ),
            *(
                RelationshipTuple(
                    ObjectRef("scope/message", str(n)), "approved", SubjectRef.of("auth/user", "*")
                )
                for n in (1, 2)
            ),
        ]
    )
    assert (
        list(
            ScopePart.objects.with_actor(ADMIN)
            .order_by("fragment_id")
            .values_list("fragment_id", flat=True)
        )
        == expected
    )
    for part in parts:
        answer = local.check_access(subject=ADMIN, action="read", resource=to_object_ref(part))
        assert answer.allowed == (part.fragment_id in expected)
        if part.fragment_id == 2 and " - " in expression:
            assert answer == CheckResult.conditional(["ok"])
    with pytest.raises(MissingActorError):
        ScopePart.objects.exists()


@pytest.mark.parametrize("storage", ["denormalized", "registry"])
@pytest.mark.parametrize("shared,pure", [(False, False), (True, False), (True, True)])
def test_parent_universal_witness_observes_revocation_and_expiration(
    storage, shared, pure, settings, monkeypatch
):
    settings.REBAC_LOCAL_BACKEND_STORAGE = storage
    schema = "use expiration\n" + SCHEMA.replace(
        "relation direct: auth/user | auth/group#member",
        "relation direct: auth/user | auth/group#member with expiration",
    )
    if pure:
        schema = schema.replace(
            "permission read = ((admin->member + direct) + group) + thread->read",
            "permission read = admin->member",
        )
    local = install_schema(_shared_schema(schema) if shared else schema)
    _small_rows()
    now = timezone.now()
    deadline = now + timedelta(minutes=1)
    edge = RelationshipTuple(ObjectRef("scope/role", "admin"), "direct", ADMIN, expires_at=deadline)
    local.write_relationships([edge])
    scoped = ScopePart.objects.with_actor(ADMIN).scoped()
    assert scoped.count() == 3
    local.delete_relationship(edge)
    assert not scoped.exists()
    local.write_relationships([edge])
    assert scoped.count() == 3
    monkeypatch.setattr("django.utils.timezone.now", lambda: deadline)
    assert not scoped.exists()


@pytest.mark.parametrize("storage", ["denormalized", "registry"])
@pytest.mark.parametrize("mixed_actors", [False, True])
def test_embedded_scopes_preserve_each_actor(storage, mixed_actors, settings, tmp_path):
    settings.REBAC_LOCAL_BACKEND_STORAGE = storage
    _policy()
    _small_rows()
    _analyze()
    rows = ScopePart.objects.with_actor(ADMIN)
    for n in range(3):
        actor = SubjectRef.of("auth/user", "denied") if mixed_actors and n == 2 else ADMIN
        rows = rows.annotate(
            **{
                f"allowed_{n}": Exists(
                    ScopeMessage.objects.with_actor(actor).filter(pk=OuterRef("message_id"))
                )
            }
        )
    rows = rows.scoped()
    sql, params = rows.query.get_compiler(using="default").as_sql()
    report = {
        "sql": sql,
        "params": params,
        "fences": len(re.findall(r'"_*rebac_fence_[0-9a-f]+" AS', sql)),
    }
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, params)
            report["plan"] = cursor.fetchone()[0][0]
    (tmp_path / "embedded-fences.json").write_text(json.dumps(report, indent=2, default=str))
    assert report["fences"] == 1, sql
    assert all(
        row.allowed_0 and row.allowed_1 and row.allowed_2 == (not mixed_actors) for row in rows
    )


@pytest.mark.parametrize("storage", ["denormalized", "registry"])
def test_embedded_scopes_keep_distinct_policy_fences(storage, settings):
    settings.REBAC_LOCAL_BACKEND_STORAGE = storage
    first = _policy()
    _small_rows()
    old = first.queryset_filter(model=ScopePart, subject=ADMIN, action="read", using="default")
    install_schema(SCHEMA + "\ndefinition scope/extra {}")
    rows = ScopePart.objects.with_actor(ADMIN).filter(old).scoped()
    sql, _params = rows.query.get_compiler(using="default").as_sql()
    assert len(re.findall(r'"_*rebac_fence_[0-9a-f]+" AS', sql)) == 2
    assert rows.count() == 3
    # The old backend is independent of the current one. A new manual
    # revision on it must not borrow the current backend's passing fence.
    from rebac.schema import parse_zed

    first.set_schema(parse_zed(SCHEMA + "\ndefinition scope/changed {}"))
    assert not rows.exists()


@pytest.mark.parametrize("storage", ["denormalized", "registry"])
@pytest.mark.parametrize("same_role", [False, True])
def test_uniform_fallback_does_not_assume_a_different_role_or_caveat_bound(
    storage, same_role, settings
):
    settings.REBAC_LOCAL_BACKEND_STORAGE = storage
    schema = (
        _shared_schema(SCHEMA)
        .replace(
            "relation direct: auth/user | auth/group#member",
            "relation direct: auth/user | auth/user with enabled | auth/group#member",
        )
        .replace(
            "permission read = (admin->member + direct) + group",
            "permission read = authenticated - admin->member",
        )
        .replace(
            "permission read = ((admin->member + direct) + group) + thread->read",
            "permission read = admin->member + thread->read",
        )
    )
    if not same_role:
        schema = schema.replace("rebac:const=admin", "rebac:const=other", 1)
    local = install_schema("caveat enabled(ok bool) { ok }\n" + schema)
    parts = _small_rows()
    conditional = RelationshipTuple(
        ObjectRef("scope/role", "admin"), "direct", ADMIN, caveat_name="enabled"
    )
    local.write_relationships([conditional])
    rows = ScopePart.objects.with_actor(ADMIN).order_by("fragment_id").scoped()
    assert list(rows.values_list("fragment_id", flat=True)) == ([] if same_role else [1, 2, 3])
    for part in parts:
        answer = local.check_access(subject=ADMIN, action="read", resource=to_object_ref(part))
        if same_role:
            assert answer == CheckResult.conditional(["ok"])
        else:
            assert answer.allowed
    local.delete_relationship(conditional)
    # The same prepared statement now takes the inherited negative path.
    assert list(rows.values_list("fragment_id", flat=True)) == [1, 2, 3]
    local.write_relationships(
        [RelationshipTuple(ObjectRef("scope/role", "admin"), "direct", ADMIN)]
    )
    assert list(rows.values_list("fragment_id", flat=True)) == [1, 2, 3]


@pytest.mark.parametrize("levels", [4, pytest.param(9, marks=pytest.mark.slow)])
def test_field_arrow_diamond_keeps_shared_predicate_definitions(levels):
    def schema(branching):
        lines = [
            "definition auth/user {}",
            "definition blog/folder {",
            "relation parent: blog/folder // rebac:field=parent",
            "relation viewer: auth/user",
        ]
        for n in range(levels):
            expression = f"viewer + parent->p{n + 1}"
            if branching:
                expression = f"({expression}) + parent->q{n + 1}"
            lines += [f"permission p{n} = {expression}", f"permission q{n} = p{n} + viewer"]
        lines += [
            f"permission p{levels} = viewer",
            f"permission q{levels} = viewer",
            "permission read = p0",
            "}",
        ]
        return "\n".join(lines)

    install_schema(schema(False))
    single, _ = Folder.objects.with_actor(ADMIN).scoped().query.sql_with_params()
    local = install_schema(schema(True))
    Folder._base_manager.bulk_create(
        [
            Folder(id=n, name=f"level-{n}", parent_id=n + 1 if n <= levels else None)
            for n in range(1, levels + 2)
        ]
    )
    local.write_relationships(
        [RelationshipTuple(ObjectRef("blog/folder", str(levels + 1)), "viewer", ADMIN)]
    )
    rows = Folder.objects.with_actor(ADMIN).filter(name="level-1").scoped()
    sql, _ = rows.query.sql_with_params()
    assert len(re.findall(r'"rebac_ids_[0-9a-f]+" AS', sql)) >= levels - 1
    assert " AS NOT MATERIALIZED (" not in sql
    # Branching doubles the paths at each level, but not the emitted text.
    assert len(sql) < 3 * len(single)
    assert len(sql) < 3000 * (levels + 1)
    if levels == 9 and ctes.counts_cte_copies(connection):
        # Doubled nine times the statement is 2.9 MB in place, more than the library
        # writes out, and SQLite 3.54 and later refuse it as written (Known limits).
        with pytest.raises(OperationalError, match="nested too deep"):
            list(rows.values_list("pk", flat=True))
        return
    assert list(rows.values_list("pk", flat=True)) == [1]
    assert not Folder.objects.with_actor(MEMBER).filter(name="level-1").exists()
    if connection.vendor == "postgresql" and connection.pg_version >= 170000:
        explained = json.loads(rows.explain(format="json", memory=True))[0]
        assert explained["Planning"]["Memory Used"] < 8192
        print(
            "SCOPE_DIAMOND "
            + json.dumps(
                {
                    "levels": levels,
                    "sql_bytes": len(sql.encode()),
                    "planner_memory_kb": explained["Planning"]["Memory Used"],
                },
                sort_keys=True,
            )
        )


@pytest.mark.parametrize("storage", ["denormalized", "registry"])
def test_field_target_checks_every_row_of_a_nonunique_identity(storage, settings, monkeypatch):
    settings.REBAC_LOCAL_BACKEND_STORAGE = storage
    monkeypatch.setattr(Folder._meta, "rebac_id_attr", "name", raising=False)
    local = install_schema("""
        definition auth/user {}
        definition blog/folder {
            relation member: auth/user // rebac:const={"target_id":"admin","filters":{"is_active":true}}
            permission read = member
        }
        definition blog/post {
            relation folder: blog/folder // rebac:field=folder
            permission read = folder->read
            permission excluded = authenticated - folder->read
        }
    """)
    first, _, other = Folder._base_manager.bulk_create(
        [
            Folder(name="shared", is_active=False),
            Folder(name="shared", is_active=True),
            Folder(name="other", is_active=False),
        ]
    )
    inherited, hidden = Post._base_manager.bulk_create(
        [Post(title="shared identity", folder=first), Post(title="other", folder=other)]
    )
    for action, expected in (("read", inherited), ("excluded", hidden)):
        assert list(
            Post.objects.with_actor(ADMIN).with_action(action).values_list("pk", flat=True)
        ) == [expected.pk]
        for post in (inherited, hidden):
            assert local.check_access(
                subject=ADMIN, action=action, resource=to_object_ref(post)
            ).allowed == (post.pk == expected.pk)


@pytest.mark.scale
@pytest.mark.slow
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("scope_mode", ["outside", "inside"])
@pytest.mark.parametrize("storage", ["denormalized", "registry"])
@pytest.mark.parametrize("shape", ["single", "shared", "arrow_only"])
def test_selective_child_scale(storage, shape, scope_mode, settings, subtests, tmp_path):
    _scale_matrix(storage, shape, scope_mode, settings, subtests, tmp_path)


@pytest.mark.scale
@pytest.mark.slow
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("scope_mode", ["outside", "inside"])
@pytest.mark.parametrize("storage", ["denormalized", "registry"])
def test_scope_embedding_planning(storage, scope_mode, settings, subtests, tmp_path):
    _scale_matrix(storage, "single", scope_mode, settings, subtests, tmp_path, planning_only=True)


def _scale_matrix(storage, shape, scope_mode, settings, subtests, tmp_path, *, planning_only=False):
    """Warm, deterministic narrow/broad matrix; timings are evidence, not gates."""
    from django.db import DatabaseError, transaction

    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL scale benchmark")
    settings.REBAC_LOCAL_BACKEND_STORAGE = storage
    _policy()
    schema = SCHEMA
    if shape == "arrow_only":
        schema = schema.replace(
            "permission read = ((admin->member + direct) + group) + thread->read",
            "permission read = thread->read",
        )
    if shape == "shared":
        schema = _shared_schema(schema)
    install_schema(schema)
    messages = int(os.environ.get("REBAC_SCALE_MESSAGES", "50000"))
    parts = int(os.environ.get("REBAC_SCALE_PARTS", "500000"))
    assert messages >= 105 and parts >= messages
    team = SubjectRef.of("auth/user", "team")
    large = SubjectRef.of("auth/user", "large")
    grants = (
        [RelationshipTuple(ObjectRef("auth/group", "team"), "member", team)]
        + [
            RelationshipTuple(
                ObjectRef("scope/thread", str(n)),
                "group",
                SubjectRef.of("auth/group", "team", "member"),
            )
            for n in range(20, messages + 1, 20)
        ]
        + [
            RelationshipTuple(ObjectRef("scope/thread", str(n)), "direct", large)
            for n in range(2, messages + 1, 2)
        ]
    )
    model = active_relationship_model()
    refs = {}
    if storage == "registry":
        refs = RebacResource.upsert_refs_bulk(
            sorted(
                {(t.resource.resource_type, t.resource.resource_id) for t in grants}
                | {(t.subject.subject_type, t.subject.subject_id) for t in grants}
            ),
            using="default",
        )
    tuples = []
    for grant in grants:
        fields = {
            "relation": grant.relation,
            "optional_subject_relation": grant.subject.optional_relation,
        }
        if storage == "registry":
            fields.update(
                resource_fk_id=refs[(grant.resource.resource_type, grant.resource.resource_id)],
                subject_fk_id=refs[(grant.subject.subject_type, grant.subject.subject_id)],
            )
        else:
            fields.update(
                resource_type=grant.resource.resource_type,
                resource_id=grant.resource.resource_id,
                subject_type=grant.subject.subject_type,
                subject_id=grant.subject.subject_id,
            )
        tuples.append(model(**fields))
    model._base_manager.bulk_create(tuples, batch_size=1000)
    # Fixture generation only; permission SQL always comes from Django.
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO testapp_scopethread (id, label) "
            "SELECT i, 'thread' FROM generate_series(1, %s) i",
            [messages],
        )
        cursor.execute(
            "INSERT INTO testapp_scopemessage (id, thread_id) "
            "SELECT i, i FROM generate_series(1, %s) i",
            [messages],
        )
        cursor.execute(
            "INSERT INTO testapp_scopepart (id, message_id, fragment_id) "
            "SELECT i, 1 + (i - 1) %% %s, i FROM generate_series(1, %s) i",
            [messages, parts],
        )
        cursor.execute("SHOW jit")
        default_jit = cursor.fetchone()[0]
        cursor.execute("SHOW work_mem")
        work_mem = cursor.fetchone()[0]
        cursor.execute("SET statement_timeout = '30s'")
    _analyze()
    output = Path(os.environ.get("REBAC_SCALE_REPORT", tmp_path))
    output.mkdir(parents=True, exist_ok=True)
    baseline_path = os.environ.get("REBAC_SCALE_BASELINE")
    baseline = (
        json.loads(
            (Path(baseline_path) / f"{storage}-{shape}-{scope_mode}-summary.json").read_text()
        )
        if baseline_path
        else None
    )
    report = {
        "storage": storage,
        "shape": shape,
        "scope_mode": scope_mode,
        "messages": messages,
        "parts": parts,
        "postgres": connection.pg_version,
        "work_mem": work_mem,
        "default_jit": default_jit,
        "queries": {},
        "planning": {},
    }

    suffix = "planning-summary" if planning_only else "summary"

    def save():
        (output / f"{storage}-{shape}-{scope_mode}-{suffix}.json").write_text(
            json.dumps(report, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
        )

    class Captured(Exception):
        pass

    def capture(build_rows, count=False):
        statement = None
        probes = []

        def intercept(execute, sql, params, many, context):
            nonlocal statement
            if '"testapp_scopepart"' in sql:
                statement = (sql, params)
                raise Captured
            start = perf_counter()
            result = execute(sql, params, many, context)
            probes.append(
                {"sql": sql, "params": params, "wall_ms": (perf_counter() - start) * 1000}
            )
            return result

        with evaluator_scope() if scope_mode == "inside" else nullcontext():
            with connection.execute_wrapper(intercept):
                with pytest.raises(Captured):
                    rows = build_rows()
                    rows.count() if count else list(rows)
                first = len(probes)
                first_statement = statement
                with pytest.raises(Captured):
                    rows = build_rows()
                    rows.count() if count else list(rows)
                assert statement == first_statement
        assert statement is not None
        preparation = {
            "first_statement_count": first + 1,
            "repeat_statement_count": len(probes) - first + 1,
            "first_witness_count": sum("EXISTS" in p["sql"] for p in probes[:first]),
            "repeat_witness_count": sum("EXISTS" in p["sql"] for p in probes[first:]),
            "first_probe_ms": sum(p["wall_ms"] for p in probes[:first]),
            "probe_statements": probes,
        }
        return *statement, preparation

    violations = []
    for jit in (default_jit, "off"):
        with connection.cursor() as cursor:
            cursor.execute("SET jit = " + jit)
        actors = (
            ()
            if planning_only
            else (("admin", ADMIN), ("member", MEMBER), ("team", team), ("large", large))
        )
        for name, actor in actors:
            visible = {
                n
                for n in range(1, messages + 1)
                if name == "admin"
                or (name == "member" and n in ((1,) if shape == "arrow_only" else (1, 2)))
                or (name == "team" and n % 20 == 0)
                or (name == "large" and n % 2 == 0)
            }
            for narrow in (True, False):
                ids = [
                    n
                    for n in range(1, (104 if narrow else parts) + 1)
                    if 1 + (n - 1) % messages in visible
                ]
                for count in (True, False):
                    key = f"{jit}-{name}-{'narrow' if narrow else 'broad'}-{'count' if count else 'listing'}"

                    def build_rows(actor=actor, narrow=narrow, count=count):
                        rows = ScopePart.objects.with_actor(actor)
                        if narrow:
                            rows = rows.filter(fragment_id__in=range(1, 105))
                        if shape == "shared":
                            rows = rows.filter(
                                Exists(
                                    ScopePart.objects.with_actor(actor).filter(pk=OuterRef("pk"))
                                )
                            )
                        if not count:
                            rows = rows.order_by("id").values_list("id", "message_id")[:50]
                        return rows

                    started = perf_counter()
                    sql, params, preparation = capture(build_rows, count)
                    entry = {
                        "compile_ms": round((perf_counter() - started) * 1000, 3),
                        **preparation,
                    }
                    expected = (
                        [(len(ids),)] if count else [(n, 1 + (n - 1) % messages) for n in ids[:50]]
                    )
                    entry["expected_rows"] = expected
                    report["queries"][key] = entry
                    (output / f"{storage}-{shape}-{scope_mode}-{key}-query.json").write_text(
                        json.dumps({"sql": sql, "params": params}, sort_keys=True, indent=2) + "\n"
                    )
                    if baseline_path:
                        before_query = json.loads(
                            (
                                Path(baseline_path)
                                / f"{storage}-{shape}-{scope_mode}-{key}-query.json"
                            ).read_text()
                        )
                        entry["baseline_sql_equal"] = sql == before_query["sql"]
                        entry["baseline_params_equal"] = list(params) == before_query["params"]
                        if name != "admin" or scope_mode == "outside":
                            assert entry["baseline_sql_equal"]
                            assert entry["baseline_params_equal"]
                    known = known_limitation(report, key)
                    if known is not None:
                        assert_query_identity(known, sql, params)
                    save()
                    try:
                        with transaction.atomic(), connection.cursor() as cursor:
                            entry["stage"] = "warmup"
                            cursor.execute(sql, params)  # warm-up, excluded
                            assert cursor.fetchall() == expected
                            durations = []
                            entry["stage"] = "samples"
                            for _ in range(3):
                                started = perf_counter()
                                cursor.execute(sql, params)
                                result = cursor.fetchall()
                                durations.append((perf_counter() - started) * 1000)
                                assert result == expected
                            entry.update(
                                wall_ms=round(median(durations), 3),
                                samples_ms=[round(x, 3) for x in durations],
                                rows=result,
                                stage="explain",
                            )
                            save()
                            memory = ", MEMORY" if connection.pg_version >= 170000 else ""
                            cursor.execute(
                                "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON" + memory + ") " + sql,
                                params,
                            )
                            explained = cursor.fetchone()[0][0]
                    except DatabaseError as error:
                        entry["error"] = str(error)
                        reason = (
                            f"{type(error).__name__}: {str(error).strip().splitlines()[0][:240]}"
                        )
                        violations.append(f"{key}: {entry['stage']}: {reason}")
                        save()
                        print(f"SCOPE_CELL {key} ERROR at {entry['stage']}: {reason}", flush=True)
                        continue
                    nodes = list(_nodes(explained["Plan"]))
                    rescans = [
                        n
                        for n in nodes
                        if n.get("Node Type") == "CTE Scan"
                        and n.get("Actual Loops", 0) > 1
                        and n.get("Actual Rows", 0) + n.get("Rows Removed by Filter", 0) > 1
                    ]
                    entry.update(
                        {
                            "wall_ms": round(median(durations), 3),
                            "samples_ms": [round(x, 3) for x in durations],
                            "planning_ms": explained["Planning Time"],
                            "execution_ms": explained["Execution Time"],
                            "rows": result,
                            "sql_bytes": len(sql.encode()),
                            "planner_memory_kb": explained.get("Planning", {}).get("Memory Used"),
                            "quadratic_cte_rescans": len(rescans),
                            "jit": explained.get("JIT"),
                            "stage": "complete",
                        }
                    )
                    if baseline is not None:
                        before = baseline["queries"][key]
                        if "rows" in before:
                            assert [list(row) for row in result] == before["rows"]
                            entry["baseline_rows_equal"] = True
                        else:
                            entry["baseline_rows_equal"] = None  # baseline timed out
                        if name == "admin" and "wall_ms" in before:
                            if entry["wall_ms"] > max(25, 1.25 * before["wall_ms"]):
                                violations.append(key + ": admin exceeds 1.25x baseline and 25 ms")
                            if scope_mode == "inside" and narrow:
                                if entry["wall_ms"] * 10 > before["wall_ms"]:
                                    violations.append(key + ": admin narrow gain below 10x")
                    if known is not None:
                        assert known["kind"] == "rescan"
                        assert_plan_identity(known, explained["Plan"])
                        # Strict harness equivalent: a fixed or different rescan is a
                        # hard failure outside the xfail context, as is identity drift.
                        assert_rescan_failure(known, len(rescans))
                        entry["known_limitation"] = known
                        with subtests.test(fixture=f"{storage}-{shape}-{scope_mode}", cell=key):
                            pytest.xfail(known["reason"])
                    elif rescans:
                        violations.append(key + ": CTE rescanned per caller row")
                    (output / f"{storage}-{shape}-{scope_mode}-{key}-plan.json").write_text(
                        json.dumps(explained, sort_keys=True, indent=2) + "\n"
                    )
                    save()
                    print("SCOPE_CELL " + key + " " + str(entry["wall_ms"]), flush=True)
        if shape == "single":
            for k in (1, 4, 16):

                def build_rows(k=k):
                    rows = ScopePart.objects.with_actor(team).filter(fragment_id__in=range(1, 105))
                    for _ in range(k):
                        rows = rows.filter(
                            Exists(
                                ScopeMessage.objects.with_actor(team).filter(
                                    pk=OuterRef("message_id")
                                )
                            )
                        )
                    return rows.values_list("id", flat=True)

                sql, params, preparation = capture(build_rows)
                planning_name = f"{storage}-{shape}-{scope_mode}-{jit}-{k}-planning-query.json"
                (output / planning_name).write_text(
                    json.dumps({"sql": sql, "params": params}, sort_keys=True, indent=2) + "\n"
                )
                with connection.cursor() as cursor:
                    memory = ", MEMORY" if connection.pg_version >= 170000 else ""
                    cursor.execute("EXPLAIN (SUMMARY, FORMAT JSON" + memory + ") " + sql, params)
                    explained = cursor.fetchone()[0][0]
                entry = {
                    **preparation,
                    "sql_bytes": len(sql.encode()),
                    "planning_ms": explained.get("Planning Time"),
                    "planner_memory_kb": explained.get("Planning", {}).get("Memory Used"),
                }
                report["planning"][f"{jit}-{k}"] = entry
                if baseline_path:
                    before_query = json.loads((Path(baseline_path) / planning_name).read_text())
                    entry["baseline_sql_equal"] = sql == before_query["sql"]
                    entry["baseline_params_equal"] = list(params) == before_query["params"]
                    assert entry["baseline_sql_equal"] and entry["baseline_params_equal"]
                if connection.pg_version >= 170000 and baseline is not None:
                    before_memory = baseline["planning"][f"{jit}-{k}"]["planner_memory_kb"]
                    entry["baseline_planner_memory_kb"] = before_memory
                    # SQL/parameters were asserted identical above. The accepted
                    # contract records memory variation for identical statements;
                    # this is a measurement, not an independent memory ceiling.
                    entry["planner_memory_delta_kb"] = entry["planner_memory_kb"] - before_memory
                save()
    assert not violations, violations


@pytest.mark.scale
@pytest.mark.parametrize("scope", [None, (None, None), (1, None), (None, 2), (1, 2)])
@pytest.mark.parametrize("depth", [3, 19])
@pytest.mark.parametrize("surface", ["list", "point"])
def test_lineage_path_index_and_point_narrowing(scope, depth, surface, tmp_path, record_property):
    """Measure both union arms; a point may not enumerate a holder's subtree."""
    from rebac import sudo
    from tests.testapp.models import TreeNode, TreeSpace

    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL plan measurement")
    binding = {"path": "path", "parent": "parent", "width": 6}
    if scope is not None:
        binding["scope"] = ["space", "zone"]
    zed = f"""definition auth/user {{}}
    definition tree/node {{
     relation viewer: auth/user
     relation lineage: tree/node // rebac:lineage={json.dumps(binding)}
     permission read = lineage->viewer
    }}"""
    local = install_schema(zed)
    with sudo(reason="lineage plans"):
        if scope is not None and scope[0] is not None:
            TreeSpace.objects.create(pk=scope[0])
        values = {} if scope is None else {"space_id": scope[0], "zone": scope[1]}
        nodes = [TreeNode(pk=1, path="/000001/", **values)]
        for pk in range(2, depth + 1):
            nodes.append(
                TreeNode(pk=pk, parent_id=pk - 1, path=nodes[-1].path + f"{pk:06d}/", **values)
            )
        nodes.extend(
            TreeNode(pk=pk, parent_id=1, path=f"/000001/{pk:06d}/", **values)
            for pk in range(depth + 1, 513)
        )
        nodes.extend(TreeNode(pk=pk, path=f"/{pk:06d}/", **values) for pk in range(513, 8001))
        TreeNode._base_manager.bulk_create(nodes)
    local.write_relationships([RelationshipTuple(ObjectRef("tree/node", "1"), "viewer", MEMBER)])
    # Model one consumer index for this declaration; competing single-scope
    # fixtures would let the planner select a different, equally useful index.
    if scope is not None:
        with connection.schema_editor() as editor:
            for index in TreeNode._meta.indexes:
                if index.name in {"tree_path", "tree_scope_path"}:
                    editor.remove_index(TreeNode, index)
    # ANALYZE is test-only planner setup, never a library permission statement.
    with connection.cursor() as cursor:
        cursor.execute('ANALYZE "testapp_treenode"')
    statements = []

    def capture(execute, sql, params, many, context):
        if sql.lstrip().upper().startswith(("SELECT", "WITH")) and "testapp_treenode" in sql:
            statements.append((sql, params))
        return execute(sql, params, many, context)

    with connection.execute_wrapper(capture):
        if surface == "list":
            assert set(TreeNode.objects.with_actor(MEMBER).values_list("pk", flat=True)) == set(
                range(1, 513)
            )
        else:
            assert local.has_access(
                subject=MEMBER, action="read", resource=ObjectRef("tree/node", str(depth))
            )
    plans = []
    for sql, params in statements:
        with connection.cursor() as cursor:
            cursor.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, params)
            plans.append(cursor.fetchone()[0][0])
    (tmp_path / f"lineage-{scope}-{depth}-{surface}.json").write_text(
        json.dumps(plans, indent=2) + "\n"
    )
    scans = [
        node
        for plan in plans
        for node in _nodes(plan["Plan"])
        if node.get("Relation Name") == "testapp_treenode"
    ]
    assert scans, plans
    if surface == "list":
        expected = "tree_two_scope_path" if scope is not None else "tree_path"
        assert any(
            node.get("Index Name") == expected
            and "path" in node.get("Index Cond", "")
            and " >= " in node.get("Index Cond", "")
            and " <= " in node.get("Index Cond", "")
            and node.get("Actual Loops", 0) > 0
            for plan in plans
            for node in _nodes(plan["Plan"])
        ), plans
    else:
        # Every tree scan in the point predicate visits just the holder or the
        # named row; traversing the 512-row subtree would exceed this by far.
        visited = sum(
            (node["Actual Rows"] + node.get("Rows Removed by Filter", 0)) * node["Actual Loops"]
            for node in scans
        )
        assert visited < 32, scans
        assert any("id" in node.get("Index Cond", "") for node in scans), scans
    summary = [
        {
            name: node.get(name)
            for name in (
                "Node Type",
                "Index Name",
                "Index Cond",
                "Actual Rows",
                "Actual Loops",
                "Rows Removed by Filter",
            )
        }
        for node in scans
    ]
    record_property("lineage.plan", json.dumps(summary, sort_keys=True))
    (tmp_path / f"lineage-{scope}-{depth}-{surface}.json").write_text(
        json.dumps(plans, indent=2) + "\n"
    )
