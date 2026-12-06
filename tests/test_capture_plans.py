"""Write identity probes must stay bounded after empty-table ANALYZE."""

import json
import re

import pytest
from django.db import connection, transaction

from rebac import (
    ObjectRef,
    RelationshipTuple,
    SubjectRef,
    delete_relationship,
    delete_relationships,
    write_relationships,
)
from rebac.models import RebacResource, active_relationship_model
from rebac.testing import install_schema
from rebac.types import RelationshipFilter

pytestmark = [pytest.mark.scale, pytest.mark.django_db(transaction=True)]


def _nodes(node):
    yield node
    for child in node.get("Plans", ()):
        yield from _nodes(child)


def _identity_probe(node):
    """Validate the index node and its exact key terms, not substrings."""
    index = node.get("Index Name", "")
    condition = node.get("Index Cond", "")
    condition = re.sub(r"::[a-zA-Z_][a-zA-Z0-9_]*", "", condition)
    condition = condition.replace("(", "").replace(")", "")
    assert node["Node Type"] in {"Index Scan", "Index Only Scan", "Bitmap Index Scan"}, node
    if index == "rebac_rebacresource_pkey":
        assert re.search(r"(?<![\w])id\s*=", condition), node
    else:
        assert index == "rebac_resource_uniq", node
        for field in ("resource_type", "resource_id"):
            assert re.search(rf"(?<![\w]){field}\s*=", condition), node


def _capture_probe(node, native_fields):
    assert node["Node Type"] in {"Index Scan", "Index Only Scan", "Bitmap Index Scan"}, node
    assert node.get("Index Name") in {"rebac_rel_capture_idx", "rebac_reg_rel_capture_idx"}, node
    bounds = re.findall(r"ROW\((.*?)\)\s*[<>]=\s*ROW\(", node.get("Index Cond", ""))
    assert len(bounds) == 2, node
    for bound in bounds:
        columns = bound.split(",")
        assert len(columns) == len(native_fields) + 1, node
        assert "length(" in columns[0], node
        for column, field in zip(columns[1:], native_fields, strict=True):
            assert re.search(rf"(?<![\w]){field}(?![\w])", column), node


@pytest.mark.parametrize("storage", ["registry", "denormalized"])
@pytest.mark.parametrize("statistics", ["fresh", "emptied", "analyzed"])
def test_capture_probes_with_zero_statistics(settings, tmp_path, storage, statistics):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL plan and statistics guard")
    settings.REBAC_LOCAL_BACKEND_STORAGE = storage
    install_schema("""
        definition cost/person {}
        definition cost/group { relation member: cost/person }
    """)
    model = active_relationship_model()
    count = 3_000
    facts = [
        RelationshipTuple(
            ObjectRef("cost/group", "root"), "member", SubjectRef.of("cost/person", str(i))
        )
        for i in range(count)
    ]

    def seed():
        if storage == "registry":
            refs = RebacResource.upsert_refs_bulk(
                [("cost/group", "root"), *(("cost/person", str(i)) for i in range(count))]
            )
            rows = [
                model(
                    resource_fk_id=refs[("cost/group", "root")],
                    relation="member",
                    subject_fk_id=refs[("cost/person", str(i))],
                )
                for i in range(count)
            ]
        else:
            rows = [
                model(
                    resource_type="cost/group",
                    resource_id="root",
                    relation="member",
                    subject_type="cost/person",
                    subject_id=str(i),
                )
                for i in range(count)
            ]
        model.objects.bulk_create(rows, batch_size=500)

    plans = {}
    output = tmp_path / f"capture-{storage}-{statistics}.json"
    phase = "insert"
    native_fields = (
        ("resource_fk_id", "relation", "subject_fk_id", "optional_subject_relation")
        if storage == "registry"
        else (
            "resource_type",
            "resource_id",
            "relation",
            "subject_type",
            "subject_id",
            "optional_subject_relation",
        )
    )

    def guard(execute, sql, params, many, context):
        relevant = sql.lstrip("(").startswith(("SELECT", "WITH")) and (
            f'FROM "{model._meta.db_table}"' in sql or 'FROM "rebac_rebacresource"' in sql
        )
        key = f"{phase}\n{sql}"
        if relevant and key not in plans:
            with connection.cursor() as cursor:
                cursor.execute("EXPLAIN (FORMAT JSON) " + sql, params)
                plan = cursor.fetchone()[0][0]
                plans[key] = plan
                output.write_text(json.dumps(plans, indent=2) + "\n")
                # Preflight before executing: the old capture can run for minutes.
                for node in _nodes(plan["Plan"]):
                    table = node.get("Relation Name", "")
                    index = node.get("Index Name", "")
                    condition = node.get("Index Cond", "")
                    assert not (
                        node["Node Type"] == "Seq Scan"
                        and table in {model._meta.db_table, "rebac_rebacresource"}
                    ), ("capture must probe identities, not scan a table", node)
                    if table == "rebac_rebacresource" or index == "rebac_resource_uniq":
                        if index:
                            _identity_probe(node)
                    elif index.endswith("_pkey"):
                        assert re.search(r"(?<![\w])id\s*=", condition), node
                    elif index:
                        _capture_probe(node, native_fields)
                # A locking output subplan must consume an already sorted
                # input. A second outer sort is harmless; locking below the
                # first binary sort is not.
                for node in _nodes(plan["Plan"]):
                    locking_output = any(
                        child.get("Parent Relationship") == "SubPlan"
                        and any(part["Node Type"] == "LockRows" for part in _nodes(child))
                        for child in node.get("Plans", ())
                    )
                    if locking_output:
                        inputs = [
                            part
                            for child in node.get("Plans", ())
                            if child.get("Parent Relationship") not in {"InitPlan", "SubPlan"}
                            for part in _nodes(child)
                        ]
                        assert any(
                            part["Node Type"] == "Sort"
                            and len(part["Sort Key"]) == 6
                            and all('COLLATE "C"' in key for key in part["Sort Key"])
                            for part in inputs
                        ), ("row locks must consume the binary-sorted input", node)
                cursor.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, params)
                plan = cursor.fetchone()[0][0]
                plans[key] = plan
                output.write_text(json.dumps(plans, indent=2) + "\n")
            visits = sum(
                (node.get("Actual Rows", 0) + node.get("Rows Removed by Filter", 0))
                * node.get("Actual Loops", 0)
                for node in _nodes(plan["Plan"])
                if "Scan" in node["Node Type"]
            )
            # A single-row lookup must not walk the 3,000 seeded rows.
            # Count bounded probe executions from plan nodes; batch statements
            # retain their existing aggregate bound, independent of SQL text.
            units = sum(
                node.get("Actual Loops", 0)
                for node in _nodes(plan["Plan"])
                if node.get("Index Name")
                in {"rebac_rel_capture_idx", "rebac_reg_rel_capture_idx", "rebac_resource_uniq"}
            )
            visit_limit = min(3_200, max(50, 16 * units))
            assert visits <= visit_limit, (
                "identity probe visited unrelated rows",
                visits,
                visit_limit,
                plan,
            )
            buffers = plan["Plan"].get("Shared Hit Blocks", 0) + plan["Plan"].get(
                "Shared Read Blocks", 0
            )
            # A registry snapshot reads the key, row and two stored endpoints.
            assert buffers <= 4_800, ("identity batch walked unrelated index pages", buffers, plan)
        return execute(sql, params, many, context)

    with transaction.atomic():
        # Populate pages first: a newly created empty table misses the incident.
        if statistics != "fresh":
            seed()
            with connection.cursor() as cursor:
                for table in (model._meta.db_table, "rebac_rebacresource"):
                    cursor.execute(f"ANALYZE {connection.ops.quote_name(table)}")
            model.objects.all().delete()
            RebacResource.objects.all().delete()
        with connection.cursor() as cursor:
            for table in (model._meta.db_table, "rebac_rebacresource"):
                cursor.execute(f"ANALYZE {connection.ops.quote_name(table)}")
                cursor.execute("SELECT reltuples FROM pg_class WHERE relname = %s", [table])
                assert cursor.fetchone()[0] == 0
        seed()
        if statistics == "analyzed":
            with connection.cursor() as cursor:
                for table in (model._meta.db_table, "rebac_rebacresource"):
                    cursor.execute(f"ANALYZE {connection.ops.quote_name(table)}")
        with connection.execute_wrapper(guard):
            write_relationships(
                [
                    RelationshipTuple(
                        ObjectRef("cost/group", "root"),
                        "member",
                        SubjectRef.of("cost/person", "new"),
                    )
                ]
            )
            phase = "touch"
            write_relationships(reversed(facts))
            phase = "delete"
            delete_relationship(facts[-1])
        assert model.objects.count() == count
        if storage == "registry" and statistics == "emptied":

            def main_nodes(node):
                yield node
                for child in node.get("Plans", ()):
                    if child.get("Parent Relationship") not in {"InitPlan", "SubPlan"}:
                        yield from main_nodes(child)

            def broad_guard(execute, sql, params, many, context):
                if sql.startswith("SELECT") and "FOR UPDATE" in sql:
                    with connection.cursor() as cursor:
                        cursor.execute("EXPLAIN (FORMAT JSON) " + sql, params)
                        plan = cursor.fetchone()[0][0]
                        assert not any(
                            node.get("Relation Name") == "rebac_rebacresource"
                            for node in main_nodes(plan["Plan"])
                        ), "type-wide captures must not join and rescan registry identities"
                        cursor.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, params)
                        plan = cursor.fetchone()[0][0]
                    visits = sum(
                        (node.get("Actual Rows", 0) + node.get("Rows Removed by Filter", 0))
                        * node.get("Actual Loops", 0)
                        for node in _nodes(plan["Plan"])
                        if "Scan" in node["Node Type"]
                    )
                    assert visits <= count * 20, ("type-wide capture did superlinear work", plan)
                    (tmp_path / "type-wide-capture.json").write_text(json.dumps(plan, indent=2))
                return execute(sql, params, many, context)

            with connection.execute_wrapper(broad_guard):
                delete_relationships(RelationshipFilter(resource_type="cost/group"))
            assert model.objects.count() == 0
    assert any("FOR UPDATE" in sql for sql in plans), "must exercise ordered TOUCH locks"
    assert any(
        "caveat_context" in sql and "FOR UPDATE" not in sql and "touch\n" in sql for sql in plans
    ), "must exercise batched stored after-images"


@pytest.mark.parametrize("kind", ["arrows", "sets"])
def test_caveat_candidates_probe_registry_identities(settings, tmp_path, kind):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL registry candidate plan guard")
    settings.REBAC_LOCAL_BACKEND_STORAGE = "registry"
    local = install_schema("""
        caveat flag(on bool, n int) { on && n >= -1 }
        definition auth/user {}
        definition cost/group { relation member: auth/user | cost/group#member with flag }
        definition cost/doc {
            relation reader: auth/user with flag | cost/group#member
            relation grp: cost/group with flag
            permission read = reader + grp->member
        }
    """)
    count = 2_000
    facts = [
        RelationshipTuple(
            ObjectRef("cost/doc", "one") if kind == "arrows" else ObjectRef("cost/group", "root"),
            "grp" if kind == "arrows" else "member",
            SubjectRef.of("cost/group", f"g{i}", "" if kind == "arrows" else "member"),
            caveat_name="flag",
            caveat_context={"n": i},
        )
        for i in range(count)
    ] + [
        RelationshipTuple(
            ObjectRef("cost/doc", "one"),
            "reader",
            SubjectRef.of("auth/user", "1"),
            caveat_name="flag",
            caveat_context={"n": -1},
        )
    ]
    if kind == "sets":
        facts.append(
            RelationshipTuple(
                ObjectRef("cost/doc", "one"),
                "reader",
                SubjectRef.of("cost/group", "root", "member"),
            )
        )
    model = active_relationship_model()
    plans = []

    def candidates(node):
        # Existing recursive-step guards own the closure CTEs. Inspect the
        # caveat selection itself, including scalar metadata subplans.
        if node.get("Subplan Name", "").startswith("CTE "):
            return
        yield node
        for child in node.get("Plans", ()):
            yield from candidates(child)

    def guard(execute, sql, params, many, context):
        if sql.startswith("WITH RECURSIVE") and (
            'SELECT DISTINCT "rebac_relationshipregistry"."caveat_name"' in sql
            or 'AS "caveat_context"' in sql
        ):
            with connection.cursor() as cursor:
                cursor.execute("EXPLAIN (FORMAT JSON) " + sql, params)
                plan = cursor.fetchone()[0][0]
                plans.append(plan)
                (tmp_path / "caveat-candidates.json").write_text(json.dumps(plans, indent=2))
                for node in _nodes(plan["Plan"]):
                    if node["Node Type"] == "Recursive Union":
                        for step in _nodes(node["Plans"][1]):
                            if step.get("Relation Name") == "rebac_rebacresource":
                                _identity_probe(step)
                for node in candidates(plan["Plan"]):
                    if node.get("Relation Name") == "rebac_rebacresource":
                        _identity_probe(node)
        return execute(sql, params, many, context)

    with transaction.atomic():
        local.write_relationships(facts)
        model.objects.all().delete()
        RebacResource.objects.all().delete()
        with connection.cursor() as cursor:
            for table in (model._meta.db_table, "rebac_rebacresource"):
                cursor.execute(f"ANALYZE {connection.ops.quote_name(table)}")
        local.write_relationships(facts)
        with connection.execute_wrapper(guard):
            answer = local.check_access(
                subject=SubjectRef.of("auth/user", "1"),
                action="read",
                resource=ObjectRef("cost/doc", "one"),
            )
        assert (answer.result.value, answer.conditional_on) == ("CONDITIONAL_PERMISSION", ("on",))
    assert plans, "must preflight the caveat-instance selection"


def test_nested_lower_bound_probes_registry_identities(settings, tmp_path):
    """An empty estimate cannot turn seeds/point reads into metadata rescans."""
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL registry lower-bound plan guard")
    settings.REBAC_LOCAL_BACKEND_STORAGE = "registry"
    local = install_schema("""
        caveat flag(on bool) { on }
        definition auth/user {}
        definition cost/group {
            relation member: auth/user | auth/user with flag | cost/group#member
        }
        definition cost/doc {
            relation reader: auth/user | auth/user with flag | cost/group#member
            permission read = reader
        }
    """)
    facts = [
        RelationshipTuple(
            ObjectRef("cost/group", "child"), "member", SubjectRef.of("auth/user", str(i))
        )
        for i in range(100, 2100)
    ] + [
        RelationshipTuple(
            ObjectRef("cost/group", "child"),
            "member",
            SubjectRef.of("auth/user", "1"),
            caveat_name="flag",
        ),
        RelationshipTuple(
            ObjectRef("cost/group", "parent"),
            "member",
            SubjectRef.of("cost/group", "child", "member"),
        ),
        RelationshipTuple(
            ObjectRef("cost/doc", "one"),
            "reader",
            SubjectRef.of("cost/group", "parent", "member"),
        ),
    ]
    model = active_relationship_model()
    plans = []

    def guard(execute, sql, params, many, context):
        if sql.startswith(("SELECT", "WITH")) and "rebac_relationshipregistry" in sql:
            with connection.cursor() as cursor:
                cursor.execute("EXPLAIN (FORMAT JSON) " + sql, params)
                plan = cursor.fetchone()[0][0]
            plans.append(plan)
            (tmp_path / "nested-lower-bound.json").write_text(json.dumps(plans, indent=2))
            # Check before execution: the regressed plan repeatedly walks the
            # entire identity primary-key index for a seed or point read.
            for node in _nodes(plan["Plan"]):
                if node.get("Relation Name") == "rebac_rebacresource":
                    _identity_probe(node)
        return execute(sql, params, many, context)

    with transaction.atomic():
        local.write_relationships(facts)
        model.objects.all().delete()
        RebacResource.objects.all().delete()
        with connection.cursor() as cursor:
            for table in (model._meta.db_table, "rebac_rebacresource"):
                cursor.execute(f"ANALYZE {connection.ops.quote_name(table)}")
                cursor.execute("SELECT reltuples FROM pg_class WHERE relname = %s", [table])
                assert cursor.fetchone()[0] == 0
        local.write_relationships(facts)
        with connection.execute_wrapper(guard):
            answer = local.check_access(
                subject=SubjectRef.of("auth/user", "1"),
                action="read",
                resource=ObjectRef("cost/doc", "one"),
            )
        assert (answer.result.value, answer.conditional_on) == ("CONDITIONAL_PERMISSION", ("on",))
    assert plans, "must preflight the lower-bound seed and point reads"
