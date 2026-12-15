"""Exact generic read specialization, observed only through consumer APIs and SQL capture."""

from contextlib import contextmanager

import pytest
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.db.models import BooleanField, Case, Exists, F, OuterRef, Q, Subquery, Value, When
from django.test.utils import CaptureQueriesContext
from hypothesis import given
from hypothesis import strategies as st

from rebac import (
    CheckItem,
    ObjectRef,
    RelationshipTuple,
    SubjectRef,
    backend,
    generic_target,
    permission_expression,
    system_context,
    write_relationships,
)
from rebac.field_visibility import redacted_fields
from rebac.testing import count_scopes
from spec.app.models import CodedFolder, Doc, Folder, GenericEdge, Key
from spec.scenarios.review import edge, subject, world
from spec.security import security_world
from spec.surfaces import library
from spec.surfaces.spicedb import SpiceDB

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.spicedb]
TYPE = "spec/genericedge"
SCHEMA = """
    definition spec/person {}
    definition spec/folder {
        relation viewer: spec/person
        permission read = viewer
    }
    definition spec/doc {
        relation viewer: spec/person
        permission read = viewer
    }
    definition spec/genericedge {
        relation viewer: spec/person
        relation folder: spec/folder // rebac:field=target
        relation doc: spec/doc // rebac:field=target
        relation other_folder: spec/folder // rebac:field=other
        relation other_doc: spec/doc // rebac:field=other
        relation previous: spec/genericedge // rebac:field=previous
        permission via_parent = (folder->read + doc->read)
        permission via_alias = (folder->read + doc->read)
        permission via_other = (other_folder->read + other_doc->read)
        permission read = ((viewer + via_parent) + previous->via_parent)
        permission alias = ((viewer + via_parent) + previous->via_parent)
        permission safe = ((viewer + via_parent) - previous->via_parent)
        permission intersection = (via_parent & previous->via_parent)
        permission negative_intersection = (viewer - (via_parent & previous->via_parent))
        permission double_negative = (viewer - (previous->via_parent - via_parent))
        permission both = (via_parent & via_other)
        permission write = (viewer + via_parent)
        permission delete = (viewer + via_parent)
    }
"""
# id, target type (None/unknown are deliberate), target id, previous, other type.
ROWS = (
    (1, "folder", 1, 2, "doc"),
    (2, "doc", 1, None, "folder"),
    (3, None, None, None, "folder"),
    (4, "unknown", 1, None, None),
    (5, "folder", 999, None, "doc"),  # dangling: no projected relation
    (6, "doc", 1, 1, None),
    (7, "folder", 1, 2, "doc"),
    (8, None, None, 1, "unknown"),
)
ACTIONS = (
    "via_parent",
    "via_other",
    "read",
    "alias",
    "safe",
    "intersection",
    "negative_intersection",
    "double_negative",
    "both",
)
DEFAULT_GRANTS = frozenset({("folder", "alice"), ("doc", "bob")})
DEFAULT_VIEWERS = (
    (1, "alice"),
    (3, "alice"),
    (4, "alice"),
    (5, "bob"),
    (6, "alice"),
    (7, "bob"),
    (8, "bob"),
    (999, "alice"),
)


@contextmanager
def materialized(
    oracle_channel, grants=DEFAULT_GRANTS, *, schema=SCHEMA, rows=ROWS, viewers=DEFAULT_VIEWERS
):
    facts = [edge(f"spec/{kind}:1#viewer@spec/person:{actor}") for kind, actor in sorted(grants)]
    facts += [edge(f"{TYPE}:{pk}#viewer@spec/person:{actor}") for pk, actor in viewers]
    projected = []
    for pk, kind, target_id, previous, other in rows:
        if kind in {"folder", "doc"} and target_id == 1:
            projected.append(edge(f"{TYPE}:{pk}#{kind}@spec/{kind}:1"))
        if kind == "edge" and target_id in {row[0] for row in rows}:
            projected.append(edge(f"{TYPE}:{pk}#edge@{TYPE}:{target_id}"))
        if other in {"folder", "doc"}:
            projected.append(edge(f"{TYPE}:{pk}#other_{other}@spec/{other}:1"))
        if previous is not None:
            projected.append(edge(f"{TYPE}:{pk}#previous@{TYPE}:{previous}"))
    scenario = world(schema, facts, projected=projected)
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with security_world(scenario.zed):
        with system_context(reason="exact generic read fixture"):
            folder = Folder.objects.create(pk=1)
            Doc.objects.create(pk=1)
            Key.objects.create(pk=1)
            types = {
                name: ContentType.objects.get_for_model(model)
                for name, model in (
                    ("folder", Folder),
                    ("doc", Doc),
                    ("unknown", Key),
                    ("edge", GenericEdge),
                )
            }
            for pk, kind, target_id, _previous, other in rows:
                GenericEdge.objects.create(
                    pk=pk,
                    content_type=types.get(kind),
                    object_id=target_id,
                    other_content_type=types.get(other),
                    other_object_id=1 if other else None,
                )
            for pk, _, _, previous, _ in rows:
                if previous is not None:
                    GenericEdge.objects.filter(pk=pk).update(previous_id=previous)
        write_relationships(
            RelationshipTuple(
                ObjectRef(f.type, f.id), f.relation, SubjectRef.of(f.subject.type, f.subject.id)
            )
            for f in facts
        )
        yield oracle, types, folder


def expected(oracle, actor, action, ids):
    return {
        str(pk)
        for pk in ids
        if oracle.check(subject(f"spec/person:{actor}"), action, TYPE, str(pk))
    }


def scoped(actor, action):
    return GenericEdge.objects.with_actor(SubjectRef.of("spec/person", actor)).with_action(action)


@pytest.mark.contract(
    "COST.correlated-membership", "COST.exact-generic-pruning", "SURF.queryset-row-equals-check"
)
def test_restricted_candidates_reuse_scopes_at_different_aliases(oracle_channel):
    with materialized(oracle_channel) as (oracle, _types, _folder), library.observation_scope():
        candidates = list(
            GenericEdge._base_manager.filter(object_id=1).values_list("pk", flat=True)
        )
        for actor in ("alice", "bob", "alice"):
            for action in ACTIONS:
                wanted = expected(oracle, actor, action, candidates)
                selected = scoped(actor, action).filter(object_id=1)
                nested = scoped(actor, action).filter(pk__in=selected.values("pk"))
                correlated = GenericEdge._base_manager.filter(
                    Exists(selected.filter(pk=OuterRef("pk")))
                )
                twice = GenericEdge._base_manager.filter(
                    Exists(correlated.filter(pk=OuterRef("pk")))
                )
                for rows in (selected, nested, correlated, twice):
                    assert ids(rows) == wanted, (actor, action)
                    assert rows.count() == len(wanted)
                bounded = selected.filter(pk__in=candidates[:4])
                assert ids(bounded) == wanted & set(map(str, candidates[:4]))
                predicate = backend().queryset_filter(
                    model=GenericEdge,
                    subject=SubjectRef.of("spec/person", actor),
                    action=action,
                    using="default",
                )
                rejected = GenericEdge._base_manager.filter(object_id=1).exclude(predicate)
                assert ids(rejected) == set(map(str, candidates)) - wanted


def ids(rows):
    return {str(pk) for pk in rows.values_list("pk", flat=True)}


@pytest.mark.contract(
    "COST.exact-generic-pruning",
    "SEM.gfk-relation",
    "SEM.gfk-target-gone",
    "IDENT.generic-target-lookups",
    "SURF.queryset-row-equals-check",
)
@pytest.mark.parametrize("actor", ("alice", "bob"))
def test_static_lists_edges_and_same_type_traversal(oracle_channel, actor):
    with materialized(oracle_channel) as (oracle, types, folder), library.observation_scope():
        filters = (
            Q(content_type=types["folder"]),
            Q(content_type_id__in=[types["folder"].pk, types["doc"].pk]),
            Q(content_type__isnull=True),
            Q(content_type=types["unknown"]),
            Q(**generic_target(folder).lookups(GenericEdge, "target")),
            Q(content_type=types["folder"], other_content_type=types["doc"]),
            Q(pk__in=[1, 2, 3, 4]),
            Q(content_type=types["folder"]) | Q(pk=2),
            ~Q(content_type=types["folder"]),
            Q(previous__content_type=types["folder"]),
            Q(content_type_id=F("other_content_type_id")),
            Q(
                content_type_id__in=Subquery(
                    ContentType.objects.filter(pk=types["folder"].pk).values("pk")
                )
            ),
        )
        for action in ACTIONS:
            for restriction in filters:
                candidates = list(
                    GenericEdge._base_manager.filter(restriction).values_list("pk", flat=True)
                )
                answer = expected(oracle, actor, action, candidates)
                rows = scoped(actor, action).filter(restriction)
                assert ids(rows) == answer, (actor, action, restriction)
                assert rows.count() == len(answer)
                assert (
                    list(rows.order_by("pk").values_list("pk", flat=True)[:2])
                    == sorted(map(int, answer))[:2]
                )

        # One query-independent Q can serve different literal constraints; its
        # prior rendering cannot pin a type choice onto a later clone.
        predicate = backend().queryset_filter(
            model=GenericEdge,
            subject=SubjectRef.of("spec/person", actor),
            action="read",
            using="default",
        )
        base = GenericEdge._base_manager.filter(predicate)
        for kind in ("folder", "doc", "unknown"):
            candidates = [pk for pk, target, *_ in ROWS if target == kind]
            assert ids(base.filter(content_type=types[kind])) == expected(
                oracle, actor, "read", candidates
            )

        # OuterRef keeps the query lazy; the literal proof belongs to the
        # inner edge alias, never to the folder or a previous edge.
        inner = scoped(actor, "safe").filter(content_type=types["folder"], object_id=OuterRef("pk"))
        with CaptureQueriesContext(connection) as capture:
            query = Folder._base_manager.annotate(visible=Exists(inner))
        assert len(capture) == 0
        visible = bool(expected(oracle, actor, "safe", (1, 7)))
        assert list(query.values_list("visible", flat=True)) == [visible]
        projection = GenericEdge._base_manager.filter(content_type=types["folder"]).annotate(
            can_read=permission_expression(
                GenericEdge, "safe", actor=SubjectRef.of("spec/person", actor)
            )
        )
        assert {
            str(pk) for pk, allowed in projection.values_list("pk", "can_read") if allowed
        } == expected(oracle, actor, "safe", (1, 5, 7))


@pytest.mark.contract(
    "COST.exact-generic-pruning",
    "COST.held-many-shared",
    "SEM.gfk-relation",
    "SEM.exclusion",
    "SURF.queryset-row-equals-check",
)
@given(
    grants=st.sets(
        st.tuples(st.sampled_from(("folder", "doc")), st.sampled_from(("alice", "bob"))), max_size=4
    )
)
def test_exact_batches_preserve_all_row_types(oracle_channel, grants):
    with (
        materialized(oracle_channel, grants) as (oracle, _types, _folder),
        library.observation_scope(),
    ):
        candidates = [*(str(row[0]) for row in ROWS), "999", "1000"]
        for actor_name in ("alice", "bob"):
            actor = SubjectRef.of("spec/person", actor_name)
            wanted = {
                action: expected(oracle, actor_name, action, candidates) for action in ACTIONS
            }
            assert (
                backend().held_many(
                    subject=actor, resource_type=TYPE, actions=ACTIONS, ids=reversed(candidates)
                )
                == wanted
            )
            for action in ("read", "safe", "both"):
                assert (
                    backend().held(subject=actor, resource_type=TYPE, action=action, ids=candidates)
                    == wanted[action]
                )
            items = [
                CheckItem(actor, action, ObjectRef(TYPE, pk))
                for action in ACTIONS
                for pk in candidates
            ]
            answers = backend().check_bulk_permissions(items)
            assert [answer.allowed for answer in answers] == [
                item.resource.resource_id in wanted[item.action] for item in items
            ]


@pytest.mark.contract("COST.exact-generic-pruning", "COST.bounded-pk-read")
def test_static_shape_is_query_only_and_does_not_leak_through_memo(oracle_channel):
    with materialized(oracle_channel) as (_oracle, types, _folder):
        actor = SubjectRef.of("spec/person", "alice")
        predicate = backend().queryset_filter(
            model=GenericEdge, subject=actor, action="via_parent", using="default"
        )
        base = GenericEdge._base_manager.filter(predicate)
        with CaptureQueriesContext(connection) as capture:
            sql, _ = base.filter(content_type=types["folder"]).query.sql_with_params()
        assert not capture.captured_queries
        assert Doc._meta.db_table not in sql
        assert Folder._meta.db_table in sql
        with CaptureQueriesContext(connection) as capture:
            sql, _ = base.filter(pk=1).query.sql_with_params()
        assert not capture.captured_queries
        assert Doc._meta.db_table in sql and Folder._meta.db_table in sql
        # A cold metadata cache is no license to fetch or guess type identities.
        ContentType.objects.clear_cache()
        with CaptureQueriesContext(connection) as capture:
            sql, _ = base.filter(content_type_id=types["folder"].pk).query.sql_with_params()
        assert not capture.captured_queries
        assert Doc._meta.db_table in sql and Folder._meta.db_table in sql
        ContentType.objects.get_for_model(Folder)
        predicate = backend().queryset_filter(
            model=GenericEdge, subject=actor, action="read", using="default"
        )
        sql, _ = GenericEdge._base_manager.filter(
            predicate, content_type=types["folder"]
        ).query.sql_with_params()
        # The root's doc arm is absent, but the previous row's doc arm remains.
        assert Doc._meta.db_table in sql


@pytest.mark.contract(
    "COST.exact-generic-pruning", "ENF.update-scope-rows", "ENF.delete-scope-rows"
)
def test_write_selection_and_gates_keep_all_generic_arms(oracle_channel):
    with materialized(oracle_channel) as (_oracle, types, _folder):
        # Compilation and SELECT-based selection inside both write owners must
        # keep the doc arm even though the user pins a folder content type.
        for actor, pk, operation in (("alice", 1, "update"), ("bob", 7, "delete")):
            query = scoped(actor, "via_parent").filter(content_type=types["folder"], pk=pk)
            with CaptureQueriesContext(connection) as capture:
                if operation == "update":
                    assert query.update(label="changed") == 1
                else:
                    # Bob has no folder grant, so the read scope selects no rows.
                    assert query.delete()[0] == 0
            selecting = [
                entry["sql"]
                for entry in capture
                if GenericEdge._meta.db_table in entry["sql"]
                and Folder._meta.db_table in entry["sql"]
            ]
            assert selecting
            assert all(Doc._meta.db_table in sql for sql in selecting)


@pytest.mark.contract("COST.exact-generic-pruning", "SURF.queryset-row-equals-check")
@pytest.mark.parametrize(("pk", "action"), ((3, "write"), (7, "via_parent")))
def test_bounded_scope_retargeting_preserves_a_lower_bound(oracle_channel, pk, action):
    with materialized(oracle_channel) as (oracle, types, _folder):
        actor = SubjectRef.of("spec/person", "alice")
        prepared = False
        changed = False

        def move_after_preparation(execute, sql, params, many, context):
            nonlocal prepared, changed
            if not changed and GenericEdge._meta.db_table in sql:
                # Public cursor instrumentation observes the exact two-column
                # preparation, then moves the row before the decision executes.
                if (
                    "SELECT" in sql
                    and "content_type_id" in sql
                    and "object_id" not in sql
                    and "EXISTS" not in sql
                ):
                    prepared = True
                elif prepared:
                    changed = True
                    with system_context(reason="concurrent generic retarget in spec"):
                        GenericEdge.objects.filter(pk=pk).update(
                            content_type=types["doc"], object_id=1
                        )
            return execute(sql, params, many, context)

        with connection.execute_wrapper(move_after_preparation):
            found = backend().held(subject=actor, action=action, resource_type=TYPE, ids=(str(pk),))
        if not prepared:
            assert settings.SPEC_MECHANISMS in {"on", "REBAC_BOUNDED_WALK"}
            assert found == {str(pk)} and not changed
            return
        assert changed
        # The target is now doc: only the independent viewer grant can hold.
        # No vector witness may discard that grant on the formerly NULL row.
        fresh_truth = expected(oracle, "alice", "viewer", (pk,)) if action == "write" else set()
        if oracle.check(subject("spec/person:alice"), "read", "spec/doc", "1"):
            fresh_truth.add(str(pk))
        assert found <= fresh_truth
        fresh = backend().check_access(
            subject=actor, action=action, resource=ObjectRef(TYPE, str(pk))
        )
        assert ({str(pk)} if fresh.allowed else set()) == fresh_truth
        if pk == 3:
            assert found == expected(oracle, "alice", action, (pk,)) == {"3"}


@pytest.mark.contract("COST.exact-generic-pruning", "COST.held-many-shared")
def test_batch_shape_shares_equal_permissions_and_bounds_one_scope(oracle_channel):
    with materialized(oracle_channel) as (_oracle, types, _folder):
        with system_context(reason="bounded generic group shape fixture"):
            GenericEdge.objects.bulk_create(
                [
                    GenericEdge(
                        pk=pk,
                        content_type=types["folder"]
                        if pk % 3 == 0
                        else types["unknown"]
                        if pk % 3 == 1
                        else None,
                        object_id=1,
                    )
                    for pk in range(11, 311)
                ]
            )
        actor = SubjectRef.of("spec/person", "alice")
        candidates = tuple(str(pk) for pk in range(11, 311))
        with library.observation_scope(), CaptureQueriesContext(connection) as capture:
            result = backend().held_many(
                subject=actor,
                actions=("via_parent", "via_alias"),
                resource_type=TYPE,
                ids=candidates,
            )
        allowed = {pk for pk in candidates if int(pk) % 3 == 0}
        assert result == {action: allowed for action in ("via_parent", "via_alias")}
        if settings.SPEC_MECHANISMS not in {"on", "REBAC_BOUNDED_WALK"}:
            queries = [
                entry["sql"] for entry in capture if GenericEdge._meta.db_table in entry["sql"]
            ]
            # One exact read and two bounded scopes across all three vectors;
            # equal expressions share the work. Neither scope compiles doc.
            assert len(queries) == 3
            assert all(Doc._meta.db_table not in sql for sql in queries)


@pytest.mark.contract(
    "COST.held-many-shared",
    "COST.exact-generic-pruning",
    "ENF.field-redacted-fields-pure",
    "KEYS.origin",
    "KEYS.present-types",
)
def test_generic_field_gate_materializes_one_scope_per_page(oracle_channel):
    schema = SCHEMA.replace(
        "permission write =", "permission read__label = via_parent\n        permission write ="
    )
    with materialized(oracle_channel, schema=schema) as (oracle, _types, _folder):
        readable = expected(oracle, "alice", "read__label", (row[0] for row in ROWS))
        with (
            library.observation_scope(),
            count_scopes() as counts,
            CaptureQueriesContext(connection) as capture,
        ):
            page = list(scoped("alice", "read").on_field_deny("redact").order_by("pk")[:8])
        assert {row.pk for row in page} >= {1, 3, 4, 6}
        for row in page:
            assert ("label" not in redacted_fields(row)) == (str(row.pk) in readable)
        if settings.SPEC_MECHANISMS not in {"on", "REBAC_BOUNDED_WALK"}:
            queries = [
                entry["sql"] for entry in capture if GenericEdge._meta.db_table in entry["sql"]
            ]
            # Only the lowered root can probe the column, once per evaluator.
            # The gate still reads exact page types and one compiled projection.
            keys = settings.SPEC_MECHANISMS in {"keys", "keys-reach"}
            probes = sum(n for (kind, _), n in counts.facts.items() if kind == "present-types")
            assert probes == int(keys and settings.SPEC_SCOPE == "request")
            if keys:
                assert counts.dispatched[TYPE, "read", "root", "lowered:unanchored"] == 1
            assert counts.dispatched[TYPE, "read__label", "other", "compiled:origin"] == 1
            assert len(queries) == 3 + probes
            # Any column probe must precede the page that loads the label.
            assert connection.ops.quote_name("label") in queries[probes]
            assert ContentType._meta.db_table in queries[probes + 1]


# Adversarial shapes from the independent W2 review, projected from these rows.
ADVERSARIAL_SCHEMA = """
    definition spec/person {}
    definition spec/folder {
        relation viewer: spec/person
        permission read = viewer
    }
    definition spec/doc {
        relation viewer: spec/person
        permission read = viewer
    }
    definition spec/genericedge {
        relation viewer: spec/person
        relation folder: spec/folder // rebac:field=target
        relation doc: spec/doc // rebac:field=target
        relation edge: spec/genericedge // rebac:field=target
        relation other_folder: spec/folder // rebac:field=other
        relation other_doc: spec/doc // rebac:field=other
        relation previous: spec/genericedge // rebac:field=previous
        permission via_parent = (folder->read + doc->read)
        permission read = ((viewer + via_parent) + previous->via_parent)
        permission rec = (((viewer + folder->read) + doc->read) + edge->rec)
        permission rec_prev = ((viewer + via_parent) + previous->rec_prev)
        permission excl_prev = (viewer - previous->rec)
        permission excl_rec = ((viewer + via_parent) - edge->rec)
        permission prev_rec = (viewer + previous->rec)
        permission mixed = ((viewer + via_parent) & ((other_folder->read + other_doc->read) + previous->via_parent))
        permission edge_prev = (edge->via_parent + previous->via_parent)
        permission edge_read = (via_parent + edge->read)
        permission nested_excl = (via_parent - (viewer - previous->via_parent))
    }
"""
ADVERSARIAL_ROWS = (
    (1, "folder", 1, None, None),
    (2, "doc", 1, 1, "folder"),
    (3, "edge", 1, 2, None),
    (4, "edge", 2, 3, "doc"),
    (5, "edge", 3, None, None),
    (6, None, None, 4, "folder"),
    (7, "unknown", 1, 5, None),
    (8, "edge", 5, 1, "doc"),
    (9, "edge", 8, 8, None),
    (10, "folder", 1, 4, "doc"),
    (11, "edge", 6, 2, "folder"),
    (12, "doc", 1, 11, None),
    (13, "edge", 7, 12, None),
)
ADVERSARIAL_ACTIONS = (
    "via_parent",
    "read",
    "rec",
    "rec_prev",
    "excl_prev",
    "excl_rec",
    "prev_rec",
    "mixed",
    "edge_prev",
    "edge_read",
    "nested_excl",
)
ADVERSARIAL_ACTORS = ("alice", "bob", "carol", "dave")


@pytest.mark.contract(
    "COST.exact-generic-pruning",
    "SEM.recursion-self-fk",
    "SEM.recursion-multi-type",
    "SEM.exclusion",
    "SEM.gfk-relation",
)
def test_recursive_generic_scopes_and_caller_exclusion(oracle_channel):
    viewers = ((5, "carol"), (9, "bob"), (7, "alice"), (6, "dave"), (2, "carol"), (11, "dave"))
    with (
        materialized(
            oracle_channel, schema=ADVERSARIAL_SCHEMA, rows=ADVERSARIAL_ROWS, viewers=viewers
        ) as (oracle, types, _folder),
        library.observation_scope(),
    ):
        every = [str(row[0]) for row in ADVERSARIAL_ROWS] + ["999"]
        sparse = [str(pk) for pk, kind, *_ in ADVERSARIAL_ROWS if kind != "edge"]
        restrictions = (
            Q(content_type=types["folder"]),
            Q(content_type=types["doc"]),
            Q(content_type=types["edge"]),
            Q(content_type__in=[types["edge"], types["folder"]]),
            Q(content_type__isnull=True),
            Q(content_type=types["unknown"]),
            Q(content_type=types["edge"], other_content_type=types["doc"]),
            Q(content_type=types["edge"]) & Q(content_type=types["folder"]),
        )
        for actor in ADVERSARIAL_ACTORS:
            truth = {
                action: expected(oracle, actor, action, every) for action in ADVERSARIAL_ACTIONS
            }
            for candidates in (every, sparse):
                found = backend().held_many(
                    subject=SubjectRef.of("spec/person", actor),
                    resource_type=TYPE,
                    actions=ADVERSARIAL_ACTIONS,
                    ids=candidates,
                )
                assert found == {
                    action: truth[action] & set(candidates) for action in ADVERSARIAL_ACTIONS
                }
            for action in ADVERSARIAL_ACTIONS:
                for restriction in restrictions:
                    candidates = ids(GenericEdge._base_manager.filter(restriction))
                    query = scoped(actor, action).filter(restriction)
                    assert ids(query) == truth[action] & candidates, (actor, action, restriction)
                    excluded = GenericEdge._base_manager.filter(restriction).exclude(
                        pk__in=query.values("pk")
                    )
                    assert ids(excluded) == candidates - truth[action], (actor, action, restriction)


@pytest.mark.contract("SEM.gfk-multi-type", "COST.exact-generic-pruning", "COST.held-many-shared")
@pytest.mark.parametrize("presence", ["full", "sparse", "null", "undeclared"])
def test_multi_type_backing_exact_pruning(oracle_channel, presence):
    targets = {"folder": Folder, "doc": Doc, "codedfolder": CodedFolder}
    schema = (
        "definition spec/person {}\n"
        + "\n".join(
            f"definition spec/{kind} {{\nrelation viewer: spec/person\npermission read = viewer\n}}"
            for kind in targets
        )
        + """
        definition spec/genericedge {
            relation viewer: spec/person
            relation parent: spec/folder | spec/doc | spec/codedfolder // rebac:field={"path":"target","generic":true}
            permission read = (viewer + parent->read)
            permission alias = (viewer + parent->read)
        }
    """
    )
    kinds = ("folder", "doc", "codedfolder", None, "unknown")
    facts = [edge(f"spec/{kind}:1#viewer@spec/person:alice") for kind in targets]
    facts += [edge(f"{TYPE}:{pk}#viewer@spec/person:alice") for pk in (4, 5)]
    projected = [edge(f"{TYPE}:{pk}#parent@spec/{kind}:1") for pk, kind in enumerate(targets, 1)]
    scenario = world(schema, facts, projected=projected)
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with security_world(scenario.zed):
        with system_context(reason="three-type generic pruning fixture"):
            for model in targets.values():
                model.objects.create(pk=1)
            Key.objects.create(pk=1)
            types = {
                kind: ContentType.objects.get_for_model(model)
                for kind, model in {**targets, "unknown": Key}.items()
            }
            GenericEdge.objects.bulk_create(
                [
                    GenericEdge(pk=pk, content_type=types.get(kind), object_id=1 if kind else None)
                    for pk, kind in enumerate(kinds, 1)
                ]
            )
        write_relationships(
            RelationshipTuple(
                ObjectRef(f.type, f.id), f.relation, SubjectRef.of(f.subject.type, f.subject.id)
            )
            for f in facts
        )
        candidates = {
            "full": (1, 2, 3, 4, 5),
            "sparse": (1, 4, 5),
            "null": (4,),
            "undeclared": (5,),
        }[presence]
        kept = set(targets) if presence == "full" else {"folder"} if presence == "sparse" else set()
        restriction = {
            "full": Q(content_type_id__in=[types[kind].pk for kind in targets]),
            "sparse": Q(content_type_id=types["folder"].pk),
            "null": Q(content_type__isnull=True),
            "undeclared": Q(content_type_id=types["unknown"].pk),
        }[presence]
        actor = SubjectRef.of("spec/person", "alice")
        with library.observation_scope():
            wanted = expected(oracle, "alice", "read", candidates)
            statements = []

            def capture(execute, sql, params, many, context):
                statements.append((sql, len(params or ())))
                return execute(sql, params, many, context)

            with connection.execute_wrapper(capture):
                found = backend().held_many(
                    subject=actor,
                    resource_type=TYPE,
                    actions=("read", "alias"),
                    ids=tuple(map(str, candidates)),
                )
            assert found == {"read": wanted, "alias": wanted}
            # One exact read and one shared decision, even with NULL and an
            # undeclared type, on the compiled path. The optional bounded walk
            # can prove the candidates without that statement. Oracle answers
            # remain unconditional, as in the other bounded shape tests above.
            decisions = [s for s in statements if GenericEdge._meta.db_table in s[0]]
            uses_scope = settings.SPEC_MECHANISMS not in {"on", "REBAC_BOUNDED_WALK"}
            if uses_scope:
                assert len(decisions) == 2
                for kind, model in targets.items():
                    assert (model._meta.db_table in decisions[-1][0]) == (kind in kept)
            if presence == "full":
                # The public projection stays compiled. With every type present
                # the compiled candidate has the same text. A lowered candidate
                # must retain every type and fit within the projection's size.
                predicate = backend().permission_expression(
                    model=GenericEdge,
                    subject=actor,
                    action="read",
                    using="default",
                    identity=F("pk"),
                )
                ordinary = (
                    GenericEdge._base_manager.order_by()
                    .filter(pk__in=candidates)
                    .values_list(
                        "pk",
                        Case(
                            When(predicate, then=Value(True)),
                            default=Value(False),
                            output_field=BooleanField(),
                        ),
                    )
                )
                statements.clear()
                with connection.execute_wrapper(capture):
                    assert {str(pk) for pk, allowed in ordinary if allowed} == wanted
                if settings.SPEC_MECHANISMS in {"keys", "keys-reach"}:
                    candidate, candidate_binds = decisions[-1]
                    projection, projection_binds = statements[-1]
                    assert all(model._meta.db_table in projection for model in targets.values())
                    assert len(candidate.encode()) <= len(projection.encode())
                    assert candidate_binds <= projection_binds
                elif uses_scope:
                    assert statements[-1][0] == decisions[-1][0]
            selected = ids(GenericEdge._base_manager.filter(restriction))
            predicate = backend().queryset_filter(
                model=GenericEdge, subject=actor, action="read", using="default"
            )
            query = GenericEdge._base_manager.filter(predicate).filter(restriction)
            with CaptureQueriesContext(connection) as captured:
                sql, _ = query.query.sql_with_params()
            assert not captured.captured_queries
            assert ids(query) == expected(oracle, "alice", "read", selected)
            for kind, model in targets.items():
                assert (model._meta.db_table in sql) == (kind in kept)
            # Point preparation must also check every backing, not just the
            # first declared type of the polymorphic relation.
            for pk in candidates:
                assert backend().check_access(
                    subject=actor, action="read", resource=ObjectRef(TYPE, str(pk))
                ).allowed == (str(pk) in wanted)
