"""A SQL consumer must not bypass a queryset's lazy actor scope."""

from contextlib import nullcontext

import pytest
from django.db import connection
from django.db.models import Count, Exists, OuterRef, Prefetch, Subquery
from django_cte import CTE, with_cte

from rebac import MissingActorError, SubjectRef, actor_context, share_id_sets
from spec.app.models import Doc, Folder
from spec.scenarios.data import Row
from spec.scenarios.library import materialize
from spec.scenarios.review import edge, subject, world
from spec.surfaces.spicedb import SpiceDB

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.spicedb]

ACTOR = SubjectRef.of("auth/user", "1")
CONSUMERS = (
    "cte",
    "shared_cte",
    "subquery",
    "exists_expression",
    "in",
    "union_left",
    "union_right",
    "intersection_left",
    "intersection_right",
    "difference_left",
    "difference_right",
    "query_sql",
    "explain",
    "prefetch",
    "iterator",
    "aggregate",
    "count",
    "exists",
)


@pytest.fixture
def query_world(oracle_channel):
    scenario = world(
        """
        definition auth/user {}
        definition spec/folder {}
        definition spec/doc {
            relation reader: auth/user
            permission read = reader
        }
        """,
        [edge("spec/doc:1#reader@auth/user:1"), edge("spec/doc:2#reader@auth/user:2")],
        [Row("spec/folder", "1"), *(Row("spec/doc", str(pk), folder="1") for pk in (1, 2, 3))],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario):
        yield oracle, oracle.resources(subject("auth/user:1"), "read", "spec/doc")


def ids(rows):
    return {str(pk) for pk in rows.values_list("pk", flat=True)}


def consume(kind, rows, expected):
    plain = Doc._base_manager.order_by()
    if kind in {"cte", "shared_cte"}:
        cte = CTE(rows.values("pk"), name="permitted_docs")
        root = share_id_sets(plain) if kind == "shared_cte" else plain
        assert ids(with_cte(cte, select=cte.join(root, pk=cte.col.pk))) == expected
    elif kind == "subquery":
        inner = rows.filter(pk=OuterRef("pk")).values("pk")[:1]
        selected = plain.annotate(permitted=Subquery(inner)).values_list("pk", "permitted")
        assert {(str(pk), str(value) if value is not None else None) for pk, value in selected} == {
            (pk, pk if pk in expected else None) for pk in ("1", "2", "3")
        }
    elif kind == "exists_expression":
        assert ids(plain.filter(Exists(rows.filter(pk=OuterRef("pk"))))) == expected
    elif kind == "in":
        assert ids(plain.filter(pk__in=rows.values("pk"))) == expected
    elif kind.endswith(("_left", "_right")):
        operation, position = kind.rsplit("_", 1)
        # A REBAC root owns all its set operands. With a plain root, the
        # independent REBAC operand retains its own actor scope.
        if position == "left":
            left, right = rows.values("pk"), plain.values("pk")
            wanted = set() if operation == "difference" else expected
        else:
            plain_ids = {"2"} if operation == "union" else {"2", "3"}
            left, right = plain.filter(pk__in=plain_ids).values("pk"), rows.values("pk")
            wanted = {
                "union": plain_ids | expected,
                "intersection": plain_ids & expected,
                "difference": plain_ids - expected,
            }[operation]
        assert ids(getattr(left, operation)(right)) == wanted
    elif kind == "query_sql":
        sql, params = rows.values("pk").query.sql_with_params()
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            assert {str(row[0]) for row in cursor.fetchall()} == expected
    elif kind == "explain":
        assert rows.explain()
        assert ids(rows) == expected
    elif kind == "prefetch":
        parents = Folder._base_manager.prefetch_related(
            Prefetch("doc_set", queryset=rows, to_attr="permitted_docs")
        )
        assert {str(doc.pk) for parent in parents for doc in parent.permitted_docs} == expected
    elif kind == "iterator":
        assert {str(row.pk) for row in rows.iterator(chunk_size=1)} == expected
    elif kind == "aggregate":
        assert rows.aggregate(total=Count("pk")) == {"total": len(expected)}
    elif kind == "count":
        assert rows.count() == len(expected)
    else:
        assert kind == "exists"
        assert rows.filter(pk=3).exists() == ("3" in expected)


@pytest.mark.contract("SURF.evaluation-forms", "SURF.embedded-same-rows", "SURF.explain-same-scope")
@pytest.mark.parametrize("consumer", CONSUMERS)
@pytest.mark.parametrize("scope", ["pinned", "ambient", "absent"])
def test_query_consumers_preserve_scope(query_world, consumer, scope):
    _oracle, expected = query_world
    # Construction outside an actor context stays lazy, including the native
    # query reads Django uses to build filters, values and combined queries.
    rows = Doc.objects.filter(pk__in=(1, 2, 3)).with_action("read").order_by()
    if scope == "pinned":
        rows = rows.with_actor(ACTOR)
    context = actor_context(ACTOR) if scope == "ambient" else nullcontext()
    with context:
        if scope == "absent":
            with pytest.raises(MissingActorError):
                consume(consumer, rows, expected)
        else:
            consume(consumer, rows, expected)


@pytest.mark.contract("SURF.embedded-decided-by-statement", "SURF.embedded-same-rows")
@pytest.mark.parametrize("consumer", ["cte", "query_sql"])
def test_captured_query_decides_each_compilation(query_world, consumer):
    # Reading .query and declaring a CTE outside any actor remain lazy. The
    # same captured Query must never retain a previous caller's authority.
    source = Doc.objects.with_action("read").values("pk")
    query = source.query
    cte = CTE(source, name="late_scope")
    selected = with_cte(cte, select=cte.join(Doc._base_manager.all(), pk=cte.col.pk))

    def read():
        if consumer == "cte":
            return ids(selected.all())
        sql, params = query.sql_with_params()
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            return {str(row[0]) for row in cursor.fetchall()}

    oracle, _expected = query_world
    for wire in ("auth/user:1", "auth/user:2", "auth/user:1"):
        with actor_context(SubjectRef.of("auth/user", wire.rsplit(":", 1)[1])):
            assert read() == oracle.resources(subject(wire), "read", "spec/doc")
    with pytest.raises(MissingActorError):
        read()
