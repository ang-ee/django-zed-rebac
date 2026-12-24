"""A SQL consumer must not bypass a queryset's lazy actor scope."""

import ast
import asyncio
import gc
import json
import time
import weakref
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from datetime import timedelta
from io import StringIO
from pathlib import Path
from threading import get_ident

import pytest
from asgiref.sync import async_to_sync
from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.core.paginator import Paginator
from django.db import connection, connections, transaction
from django.db.migrations.state import ProjectState
from django.db.models import (
    BigIntegerField,
    Count,
    Exists,
    F,
    FilteredRelation,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Value,
)
from django.db.models.functions import Coalesce
from django.db.models.signals import post_init
from django.db.models.sql import compiler
from django.db.models.sql.constants import LOUTER
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django.utils.deprecation import RemovedInDjango2028Warning
from django_cte import CTE, with_cte
from django_cte.jitmixin import JITMixin, jit_mixin
from strawberry_django.resolvers import django_fetch

from rebac import (
    MissingActorError,
    ObjectRef,
    PermissionDenied,
    RebacQuerySet,
    RelationshipTuple,
    SubjectIdentity,
    SubjectRef,
    actor_context,
    app_settings,
    backend,
    display,
    evaluator_scope,
    permission_expression,
    share_id_sets,
    system_context,
    write_relationships,
)
from rebac.backends import reset_backend
from rebac.field_visibility import omitted_fields, redacted_fields
from rebac.models import SchemaDefinition, SchemaPermission
from rebac.schema import parse_zed
from rebac.snapshot import read_snapshot
from rebac.testing import count_scopes, install_schema
from spec.app.models import (
    CodedFolder,
    CodeRef,
    Doc,
    FieldCollection,
    FieldLink,
    Folder,
    FolderProfile,
    GenericEdge,
    LooseRef,
    WriteAttachment,
    WriteShelf,
)
from spec.databases import close_worker_connections
from spec.scenarios.data import Row
from spec.scenarios.library import materialize
from spec.scenarios.review import edge, subject, world
from spec.security import security_world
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


PREDICATE_SCHEMA = """
definition auth/user {}
definition spec/folder {
    relation reader: auth/user
    permission read = reader
}
definition spec/doc {
    relation reader: auth/user
    relation editor: auth/user
    permission read = reader
    permission edit = editor
}
"""


@pytest.mark.contract("ENF.set-combination-policy", "ENF.clone-no-stale-scope")
@pytest.mark.parametrize("shape", ["or", "xor", "nested"])
@pytest.mark.parametrize("explicit", [False, True], ids=["scope", "filter"])
def test_sliced_boolean_predicate(shape, explicit):
    other = SubjectRef.of("auth/user", "2")
    with security_world(PREDICATE_SCHEMA):
        with system_context(reason="sliced Boolean operands"):
            Doc.objects.bulk_create([Doc(pk=pk) for pk in range(1, 8)])
        write_relationships(
            RelationshipTuple(ObjectRef("spec/doc", str(pk)), "reader", actor)
            for actor, keys in [(ACTOR, (1, 3, 4, 6, 7)), (other, (2, 3, 5))]
            for pk in keys
        )
        rows = RebacQuerySet(model=Doc, using="default").with_actor(ACTOR).order_by("pk")
        if shape == "nested":
            combined = (rows[:1] | rows[1:3]) | rows.filter(pk__in=(5, 7))
            expected = [1, 3, 4, 7]
        else:
            combined = rows[:1] | rows[1:4] if shape == "or" else rows[:1] ^ rows[1:4]
            expected = [1, 3, 4, 6]
        if explicit:
            condition = backend().queryset_filter(
                model=Doc, subject=ACTOR, action="read", using="default"
            )
            combined = combined.filter(condition)
        assert sorted(row.pk for row in combined.all()) == expected
        # Rebinding replaces each operand's scope but preserves a caller's filter.
        assert sorted(row.pk for row in combined.with_actor(other)) == (
            [3] if explicit else [2, 3, 5]
        )
        # The removable scope itself must also be a valid Django replacement key.
        where = combined.scoped().query.where
        assert {where: expected}[where.clone()] == expected


@pytest.mark.contract(
    "CONS.policy-fence",
    "SURF.permission-expression-equals-scope",
    "SURF.subject-identity",
    "SURF.check-permission",
)
@pytest.mark.parametrize("shape", ["filter", "projection", "correlated", "point"])
def test_compiled_predicate_identity(settings, monkeypatch, shape):
    settings.REBAC_CHECK_ROW_SCOPE = False
    settings.REBAC_ACTOR_PROFILES = False
    # Observe the inner expressions handed to Django by the two operations
    # whose public results are a lazy projection and a check result.
    captured = []
    compile_node = compiler.SQLCompiler.compile

    def capture(self, node):
        if type(node).__name__ == ("_CorrelatedScope" if shape == "correlated" else "_Sql"):
            captured.append(node)
        return compile_node(self, node)

    monkeypatch.setattr(compiler.SQLCompiler, "compile", capture)

    def predicate(model=Doc, action="read", actor=ACTOR):
        local = backend()
        if shape == "filter":
            return local.queryset_filter(model=model, subject=actor, action=action, using="default")
        if shape == "projection":
            return local.permission_expression(
                model=model, subject=actor, action=action, using="default", identity=F("pk")
            )
        captured.clear()
        if shape == "correlated":
            column = "pk" if actor == ACTOR else "parent_id"
            projection = permission_expression(
                model, action, actor=SubjectIdentity("auth/user", F(column))
            )
            model._base_manager.annotate(allowed=projection).query.sql_with_params()
        else:
            local.check_access(
                subject=actor,
                action=action,
                resource=ObjectRef(model._meta.rebac_resource_type, "1"),
            )
        return captured[0]

    with security_world(PREDICATE_SCHEMA):
        first = predicate()
        # Reloading the same manual revision replaces the parsed schema tree.
        backend().set_schema(parse_zed(PREDICATE_SCHEMA))
        same = predicate()
        assert hash(first) == hash(same)
        assert first == same
        different = [
            predicate(actor=SubjectRef.of("auth/user", "2")),
            predicate(action="edit"),
            predicate(model=Folder),
        ]
        backend().set_schema(parse_zed(PREDICATE_SCHEMA + "\ndefinition spec/changed {}"))
        different.append(predicate())
        assert all(item != first for item in different)
        assert len({first, same, *different}) == 5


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


@pytest.fixture
def stored_query_world(query_world, tmp_path, monkeypatch):
    # The R050.1 fixture installs a manual policy, which needs no revision
    # SELECT. Publish the same policy through sync to exercise the DB loader.
    source = tmp_path / "permissions.zed"
    source.write_text("""
        definition auth/user {}
        definition spec/folder {}
        definition spec/doc {
            relation reader: auth/user
            permission read = reader
        }
    """)
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    call_command("rebac", "sync", stdout=StringIO(), stderr=StringIO())
    reset_backend()
    # Cold loads validate on both sides of loading. These regressions concern
    # redundant validation of the warm policy, not that race protection.
    backend().schema()
    return query_world


def revision_reads(queries):
    # Count freshness SELECTs, not the generation fence embedded in the data
    # statement, and not unrelated profile, caveat or field-permission reads.
    quote = connection.ops.quote_name
    column = f"{quote('rebac_schemageneration')}.{quote('revision')}"
    return sum(query["sql"].startswith(f"SELECT {column} ") for query in queries)


@pytest.mark.contract("SET.schema-invalidation")
def test_schema_invalidation_covers_loader_and_backing_settings(stored_query_world):
    # Include conditional reads even when this fixture doesn't use that backing.
    # In mixed modules, exclude decision caching and SQL conversion switches.
    root = Path(__file__).resolve().parents[1] / "src" / "rebac"
    owners = {
        "backends/local.py": {
            "schema",
            "_schema_snapshot",
            "_load_schema_snapshot",
            "_read_schema_revision",
            "_load_schema_from_db",
            "_enforced_schema_errors",
        },
        "models/generation.py": {"revision"},
        "codec.py": {"identity_codec"},
        "schema/stored.py": set(),
        "schema/cache.py": set(),
        "schema/ast.py": set(),
        "schema/parser.py": set(),
        "composition.py": set(),
        "field_backing.py": set(),
        "resources.py": set(),
        "_id.py": set(),
    }
    reads = set()
    for path, functions in owners.items():
        tree = ast.parse((root / path).read_text())
        nodes = [tree]
        if functions:
            nodes = [
                node
                for node in ast.walk(tree)
                if isinstance(node, ast.FunctionDef) and node.name in functions
            ]
            assert {node.name for node in nodes} == functions, path
        for owner in nodes:
            for node in ast.walk(owner):
                if isinstance(node, ast.Attribute) and node.attr.startswith("REBAC_"):
                    reads.add(node.attr)
                # Also catch literal names passed to getattr or app_settings.problem.
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    if node.value.startswith("REBAC_") and node.value.isidentifier():
                        reads.add(node.value)

    # Exercise the actual receiver on both signals. Overriding with the
    # current value keeps every identity valid, including the type prefix.
    assert reads
    with evaluator_scope():
        for name in sorted(reads):
            before = backend().schema()
            with override_settings(**{name: getattr(app_settings, name)}):
                during = backend().schema()
                assert during is not before, name
            assert backend().schema() is not during, name


@pytest.mark.contract("SET.schema-invalidation")
def test_unrelated_settings_keep_the_pinned_policy(
    stored_query_world, settings, django_assert_num_queries
):
    with evaluator_scope():
        schema = backend().schema()
        with override_settings(
            DEBUG=not settings.DEBUG,
            REBAC_FIELD_READ_MODE="redact",
            REBAC_TRUSTED_IDS=True,
            REBAC_ANONYMOUS_TYPE="spec/guest",
        ):
            with django_assert_num_queries(0):
                assert backend().schema() is schema
        with django_assert_num_queries(0):
            assert backend().schema() is schema


@pytest.mark.contract("SET.schema-invalidation", "CONS.scope-policy-snapshot")
def test_policy_write_still_invalidates_the_pinned_policy(stored_query_world):
    definition = SchemaDefinition.objects.get(resource_type="spec/doc")
    with evaluator_scope():
        assert backend().schema().get_permission("spec/doc", "preview") is None
        SchemaPermission.objects.create(definition=definition, name="preview", expression="reader")
        assert backend().schema().get_permission("spec/doc", "preview") is not None


COMPILE_SHAPES = ("plain", "in", "exists", "subquery", "cte", "set")


def compile_rows(shape):
    outer = Doc.objects.with_actor(ACTOR).order_by()
    inner = Doc.objects.with_actor(ACTOR).order_by()
    if shape == "in":
        return outer.filter(pk__in=inner.values("pk"))
    if shape == "exists":
        return outer.annotate(permitted=Exists(inner.filter(pk=OuterRef("pk")))).filter(
            permitted=True
        )
    if shape == "subquery":
        return outer.annotate(
            permitted=Subquery(inner.filter(pk=OuterRef("pk")).values("pk")[:1])
        ).filter(permitted__isnull=False)
    if shape == "cte":
        cte = CTE(inner.values("pk"), name="compile_revision_docs")
        selected = outer.filter(pk__in=cte.queryset().with_actor(ACTOR).values("pk"))
        return with_cte(cte, select=selected)
    if shape == "set":
        # A plain root's REBAC right operand retains its own scope and goes
        # through get_compiler without expression resolution.
        return Doc._base_manager.filter(pk=99).order_by().values("pk").union(inner.values("pk"))
    assert shape == "plain"
    return outer


def render_query(query, form):
    if form == "str":
        return str(query)
    if form == "compiler":
        return query.get_compiler(connection=connection).as_sql()
    assert form == "sql_with_params"
    return query.sql_with_params()


class CompileDuringRender(Value):
    """Exercise a consumer's SQL capture inside a real queryset operation."""

    def __init__(self, shape, *, fail_first=False):
        super().__init__(True)
        self.shape = shape
        self.fail_first = fail_first

    def as_sql(self, compiler, connection):
        # Construct here too, so scope preparation and nested compiler calls
        # must share the operation that is already evaluating the outer query.
        rows = compile_rows(self.shape)
        render_query(rows.query, "compiler")
        render_query(rows.query, "sql_with_params")
        if self.fail_first:
            self.fail_first = False
            raise RuntimeError("consumer render failed")
        return super().as_sql(compiler, connection)


@pytest.mark.contract(
    "CONS.scope-policy-snapshot", "SET.schema-invalidation", "SURF.embedded-same-rows"
)
@pytest.mark.parametrize("scope", ["none", "request", "transaction"])
def test_evaluation_includes_nested_compilation(stored_query_world, settings, scope):
    settings.REBAC_FIELD_READ_MODE = "redact"
    _oracle, expected = stored_query_world
    context = evaluator_scope() if scope != "none" else nullcontext()
    atomic = transaction.atomic() if scope == "transaction" else nullcontext()
    with context, atomic:
        for repeat in range(2):
            rows = Doc.objects.with_actor(ACTOR).annotate(probe=CompileDuringRender("cte"))
            with CaptureQueriesContext(connection) as captured:
                actual = list(rows.values_list("pk", "probe"))
            assert {(str(pk), probe) for pk, probe in actual} == {(pk, True) for pk in expected}
            assert revision_reads(captured) == (0 if scope == "request" and repeat else 1)


@pytest.mark.contract("CONS.scope-policy-snapshot", "SURF.embedded-same-rows")
def test_evaluation_shares_revision_with_set_operand(stored_query_world, settings):
    settings.REBAC_FIELD_READ_MODE = "redact"
    backend().schema()
    _oracle, expected = stored_query_world
    rows = compile_rows("set")
    with CaptureQueriesContext(connection) as captured:
        assert ids(rows) == expected
    assert revision_reads(captured) == 1


@pytest.mark.contract("CONS.scope-policy-snapshot", "SURF.evaluation-forms")
@pytest.mark.parametrize("form", ["str", "compiler", "sql_with_params"])
@pytest.mark.parametrize("field_mode", ["allow", "redact"])
def test_bare_compile_validates_revision_once(stored_query_world, settings, form, field_mode):
    settings.REBAC_FIELD_READ_MODE = field_mode
    backend().schema()
    _oracle, expected = stored_query_world
    # Keep the queryset lazy and include an ordinary consumer annotation.
    rows = Doc.objects.with_actor(ACTOR).annotate(probe=Value(True)).values("pk", "probe")
    query = rows.query
    for _ in range(2):
        with CaptureQueriesContext(connection) as captured:
            rendered = render_query(query, form)
        assert revision_reads(captured) == 1
        if form != "str":
            sql, params = rendered
            with connection.cursor() as cursor:
                cursor.execute(sql, params)
                assert {(str(pk), probe) for pk, probe in cursor.fetchall()} == {
                    (pk, True) for pk in expected
                }
    # Compilation never pins a schema operation for the caller's next read.
    with CaptureQueriesContext(connection) as captured:
        assert ids(rows) == expected
    assert revision_reads(captured) == 1


@pytest.mark.contract("CONS.scope-policy-snapshot", "SURF.evaluation-forms")
@pytest.mark.parametrize("consumer", ["count", "exists", "aggregate", "explain"])
def test_scalar_evaluation_shares_revision(stored_query_world, settings, consumer):
    settings.REBAC_FIELD_READ_MODE = "redact"
    backend().schema()
    _oracle, expected = stored_query_world
    rows = (
        Doc.objects.with_actor(ACTOR).annotate(probe=CompileDuringRender("cte")).filter(probe=True)
    )
    with CaptureQueriesContext(connection) as captured:
        if consumer == "explain":
            assert rows.explain()
        else:
            consume(consumer, rows, expected)
    assert revision_reads(captured) == 1


@pytest.mark.contract("CONS.scope-policy-snapshot", "SURF.embedded-same-rows")
@pytest.mark.parametrize("shape", COMPILE_SHAPES[1:])
@pytest.mark.parametrize("form", ["str", "compiler", "sql_with_params"])
def test_bare_nested_compile_shares_revision(stored_query_world, settings, shape, form):
    settings.REBAC_FIELD_READ_MODE = "redact"
    backend().schema()
    _oracle, expected = stored_query_world
    query = compile_rows(shape).values("pk").query
    with CaptureQueriesContext(connection) as captured:
        rendered = render_query(query, form)
    assert revision_reads(captured) == 1
    if form != "str":
        sql, params = rendered
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            assert {str(row[0]) for row in cursor.fetchall()} == expected


@pytest.mark.contract(
    "CONS.scope-policy-snapshot", "CONS.policy-fence", "ENF.field-projection-refused"
)
def test_failed_compile_drops_its_operation(stored_query_world, settings):
    settings.REBAC_FIELD_READ_MODE = "redact"
    read = SchemaPermission.objects.get(definition__resource_type="spec/doc", name="read")
    SchemaPermission.objects.create(
        definition=read.definition, name="read__label", expression="reader"
    )
    backend().schema()
    with CaptureQueriesContext(connection) as captured, pytest.raises(PermissionDenied):
        Doc.objects.with_actor(ACTOR).values("label").query.sql_with_params()
    assert revision_reads(captured) == 1
    with CaptureQueriesContext(connection) as captured:
        assert ids(Doc.objects.with_actor(ACTOR)) == {"1"}
    assert revision_reads(captured) == 1


@pytest.mark.contract("CONS.scope-policy-snapshot", "CONS.policy-fence")
def test_waiting_compiler_leaves_no_ambient_operation(stored_query_world):
    rows = Doc.objects.with_actor(ACTOR).values("pk")
    compiler = rows.query.get_compiler(connection=connection)
    # Compiler allocation leaves no ambient operation. A different operation
    # validates, even while the first compiler is waiting to render.
    with CaptureQueriesContext(connection) as captured:
        assert ids(Doc.objects.with_actor(ACTOR)) == {"1"}
    assert revision_reads(captured) == 1
    sql, params = compiler.as_sql()
    permission = SchemaPermission.objects.get(definition__resource_type="spec/doc", name="read")
    permission.expression = "nil"
    permission.save(update_fields=["expression"])
    # The captured SQL is still safe if a consumer executes it directly.
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        assert cursor.fetchall() == []
    assert ids(Doc.objects.with_actor(ACTOR)) == set()


@pytest.fixture
def ordering_world(stored_query_world, monkeypatch):
    for resource_type, name in (("spec/doc", "read__label"), ("spec/folder", "read__parent")):
        SchemaPermission.objects.create(
            definition=SchemaDefinition.objects.get(resource_type=resource_type),
            name=name,
            expression="authenticated",
        )
    # order_by("folder") must inspect the related model's default ordering,
    # including its gated parent column, rather than just the local FK.
    monkeypatch.setattr(Folder._meta, "ordering", ["parent_id"])
    return stored_query_world


def ordered_read(rows, consumer):
    if consumer == "list":
        return list(rows.values_list("pk", flat=True))
    if consumer == "count":
        return rows[:2].count()  # A sliced count retains ordering.
    if consumer == "exists":
        return rows.exists()  # Existence drops ordering.
    if consumer == "aggregate":
        return rows[:2].aggregate(total=Count("pk"))
    assert consumer == "prefetch"
    parents = Folder._base_manager.prefetch_related(
        Prefetch("doc_set", queryset=rows, to_attr="permitted_docs")
    )
    return [doc.pk for parent in parents for doc in parent.permitted_docs]


@pytest.mark.contract(
    "ENF.field-ordering-as-django", "ENF.field-all-rows-not-refused", "COST.scope-one-predicate"
)
@pytest.mark.parametrize("profiles", [False, True])
@pytest.mark.parametrize("ordering", ["label", "folder__parent", "folder"])
@pytest.mark.parametrize("consumer", ["list", "count", "exists", "aggregate", "prefetch"])
def test_field_ordering_inspection_does_not_apply_scope(
    ordering_world, settings, monkeypatch, record_property, profiles, ordering, consumer
):
    settings.REBAC_ACTOR_PROFILES = profiles
    # Count preparations at the common backend boundary, including unused scopes.
    settings.REBAC_ROW_SCOPE = False
    local = backend()
    local.schema()
    scopes = []
    prepare = local._queryset_filter

    def counted_scope(*args, **kwargs):
        scopes.append((kwargs["model"], kwargs["action"]))
        return prepare(*args, **kwargs)

    monkeypatch.setattr(local, "_queryset_filter", counted_scope)
    counts = {}
    with evaluator_scope(), transaction.atomic():
        # A profile cannot be reused while relationship writes are uncommitted,
        # matching the regression's transaction, so a spurious scope costs work.
        write_relationships([RelationshipTuple(ObjectRef("spec/doc", "3"), "reader", ACTOR)])
        for mode in ("allow", "redact", "omit"):
            rows = Doc.objects.with_actor(ACTOR).on_field_deny(mode).order_by(ordering, "pk")
            scopes.clear()
            with CaptureQueriesContext(connection) as captured:
                actual = ordered_read(rows, consumer)
            expected = {"count": 2, "exists": True, "aggregate": {"total": 2}}.get(consumer, [1, 3])
            assert actual == expected
            assert scopes == [(Doc, "read")]
            counts[mode] = len(scopes)
            assert any("rebac_profile" in query["sql"] for query in captured) == profiles
    assert counts["redact"] == counts["omit"] == counts["allow"] == 1
    record_property("spec.ordering_scope_counts", str(counts))


@pytest.mark.contract("ENF.field-ordering-as-django", "SURF.evaluation-forms")
def test_field_inspection_compiler_refuses_sql(
    ordering_world, monkeypatch, django_assert_num_queries
):
    # Capture the compiler through a test-local wrapper around Django's ordering
    # resolver. No private REBAC import or compiler construction in this test.
    native = connection.ops.compiler("SQLCompiler")
    order_by_pairs = native._order_by_pairs
    inspected = []

    def observe_ordering(compiler):
        if compiler.query.model is Doc and compiler.query.order_by == ("label", "pk"):
            inspected.append(compiler)
        return order_by_pairs(compiler)

    monkeypatch.setattr(native, "_order_by_pairs", observe_ordering)
    rows = Doc.objects.with_actor(ACTOR).on_field_deny("redact").order_by("label", "pk")
    assert list(rows.values_list("pk", flat=True)) == [1]
    # The guard resolves these ordering terms before the statement renders.
    assert len(inspected) >= 2
    inspection = inspected[0]
    with django_assert_num_queries(0):
        with pytest.raises(PermissionDenied, match="inspection compiler"):
            inspection.as_sql()
        with pytest.raises(PermissionDenied, match="inspection compiler"):
            inspection.execute_sql()
        with pytest.raises(PermissionDenied, match="inspection compiler"):
            inspection.compile(Value(1))


@pytest.mark.contract("ENF.field-clause-refused", "ENF.field-ordering-as-django")
@pytest.mark.parametrize("ordering", ["label", "folder__parent", "folder"])
def test_ordering_inspection_still_refuses_hidden_fields(ordering_world, ordering):
    SchemaPermission.objects.filter(name__in=("read__label", "read__parent")).update(
        expression="nil"
    )
    rows = Doc.objects.with_actor(ACTOR).on_field_deny("redact").order_by(ordering, "pk")
    with pytest.raises(PermissionDenied, match="Cannot filter or order by gated field"):
        list(rows.values_list("pk", flat=True))
    with pytest.raises(PermissionDenied, match="Cannot filter or order by gated field"):
        rows[:1].count()
    assert rows.exists()  # Its SQL discards the forbidden ordering.


class MarkCompiler(JITMixin):
    _jit_mixin_prefix = "SpecMark"

    def as_sql(self, *args, **kwargs):
        sql, params = super().as_sql(*args, **kwargs)
        return "/* consumer compiler */ " + sql, params


class MarkQuery(JITMixin):
    _jit_mixin_prefix = "SpecMark"

    def get_compiler(self, *args, **kwargs):
        # The adapter's extension runs after REBAC's compiler factory returns.
        return jit_mixin(super().get_compiler(*args, **kwargs), MarkCompiler)


@pytest.mark.contract("CONS.scope-policy-snapshot", "SURF.embedded-same-rows")
def test_compiler_mixin_added_after_creation_keeps_its_render(stored_query_world, settings):
    settings.REBAC_FIELD_READ_MODE = "redact"
    backend().schema()
    rows = (
        Doc.objects.with_actor(ACTOR)
        .annotate(probe=CompileDuringRender("cte"))
        .values("pk", "probe")
    )
    jit_mixin(rows.query, MarkQuery)
    with CaptureQueriesContext(connection) as captured:
        sql, params = rows.query.sql_with_params()
    assert sql.startswith("/* consumer compiler */ ")
    assert revision_reads(captured) == 1
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        assert cursor.fetchall() == [(1, True)]


@pytest.mark.contract("CONS.scope-policy-snapshot", "SURF.evaluation-forms")
@pytest.mark.parametrize("rendered", [False, True])
def test_compiler_is_released_without_cyclic_collection(stored_query_world, rendered):
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        compiler = (
            Doc.objects.with_actor(ACTOR).values("pk").query.get_compiler(connection=connection)
        )
        if rendered:
            compiler.as_sql()
        reference = weakref.ref(compiler)
        del compiler
        assert reference() is None
    finally:
        if was_enabled:
            gc.enable()


@pytest.mark.contract("CONS.scope-policy-snapshot", "SURF.embedded-same-rows")
@pytest.mark.parametrize("fail_first", [False, True])
def test_second_render_validates_without_an_intervening_write(
    stored_query_world, settings, fail_first
):
    settings.REBAC_FIELD_READ_MODE = "redact"
    backend().schema()
    rows = Doc.objects.with_actor(ACTOR).annotate(
        probe=CompileDuringRender("cte", fail_first=fail_first)
    )
    with CaptureQueriesContext(connection) as captured:
        compiler = rows.values("pk", "probe").query.get_compiler(connection=connection)
        refusal = pytest.raises(RuntimeError, match="consumer render failed")
        with refusal if fail_first else nullcontext():
            compiler.as_sql()
    assert revision_reads(captured) == 1
    # No write, setting change or cache invalidation can mask a retained pin.
    # The annotation prepares fresh nested scopes on every render; a leaked
    # creation pin would serve them without this required revision read.
    for _ in range(2):
        with CaptureQueriesContext(connection) as captured:
            sql, params = compiler.as_sql()
        assert revision_reads(captured) == 1
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            assert cursor.fetchall() == [(1, True)]


def publish_compile_policy(change, *, notified):
    if notified:
        permission = SchemaPermission
    else:
        # Historical models are Django's public migration API. As in the
        # consistency suite, they reproduce a publication with no notification
        # in this process, without touching private cache generations.
        historical = ProjectState.from_apps(apps).apps
        permission = historical.get_model("rebac", "SchemaPermission")
    with transaction.atomic():
        read = permission.objects.get(definition__resource_type="spec/doc", name="read")
        if change == "add_gate":
            permission.objects.create(
                definition_id=read.definition_id, name="read__label", expression="nil"
            )
        else:
            assert change == "revoke_read"
            read.expression = "nil"
            read.save(update_fields=["expression"])
        if not notified:
            generation = historical.get_model("rebac", "SchemaGeneration")
            before = generation.objects.get(pk=1).revision
            after = "1" * 32 if before != "1" * 32 else "2" * 32
            assert generation.objects.filter(pk=1).update(revision=after) == 1


@pytest.mark.contract(
    "CONS.scope-policy-snapshot", "CONS.policy-fence", "ENF.field-projection-refused"
)
@pytest.mark.parametrize("change", ["add_gate", "revoke_read"])
@pytest.mark.parametrize("notified", [False, True])
def test_publication_between_compiler_creation_and_render(
    stored_query_world, settings, change, notified
):
    settings.REBAC_FIELD_READ_MODE = "redact"
    backend().schema()
    rows = Doc.objects.with_actor(ACTOR).values("pk", "label")
    with CaptureQueriesContext(connection) as created:
        compiler = rows.query.get_compiler(connection=connection)
    assert revision_reads(created) == 1
    publish_compile_policy(change, notified=notified)
    with CaptureQueriesContext(connection) as rendered:
        if notified and change == "add_gate":
            with pytest.raises(PermissionDenied, match="Cannot project gated field"):
                compiler.as_sql()
        else:
            sql, params = compiler.as_sql()
            with connection.cursor() as cursor:
                cursor.execute(sql, params)
                assert cursor.fetchall() == []
    if notified:
        assert revision_reads(rendered) >= 1
    else:
        # One creation/render operation cannot observe a remote publication
        # without a second read. The SQL fence must close the entire statement.
        assert revision_reads(rendered) == 0
    # An independent compile must observe the published policy, including its
    # field gates, without an explicit invalidation in the consumer.
    with CaptureQueriesContext(connection) as fresh:
        if change == "add_gate":
            with pytest.raises(PermissionDenied, match="Cannot project gated field"):
                rows.query.sql_with_params()
        else:
            sql, params = rows.query.sql_with_params()
            with connection.cursor() as cursor:
                cursor.execute(sql, params)
                assert cursor.fetchall() == []
    assert revision_reads(fresh) >= 1


def joined_cte(rows, *, fields=("pk",)):
    cte = CTE(rows.values(*fields), name="guarded_join_docs")
    return with_cte(cte, select=cte.join(rows, pk=cte.col.pk))


@pytest.mark.contract("ENF.field-projection-refused", "ENF.field-omit", "SURF.embedded-same-rows")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
@pytest.mark.parametrize("gated", [False, True])
@pytest.mark.parametrize(
    "consumer", ["list", "values", "first", "aggregate", "str", "sql_with_params"]
)
def test_joined_cte_keeps_field_enforcement(stored_query_world, settings, mode, gated, consumer):
    if gated:
        SchemaPermission.objects.create(
            definition=SchemaDefinition.objects.get(resource_type="spec/doc"),
            name="read__label",
            expression="nil",
        )
    for override in (False, True):
        settings.REBAC_FIELD_READ_MODE = "allow" if override else mode
        rows = Doc.objects.with_actor(ACTOR)
        if override:
            warning = pytest.warns(RuntimeWarning, match="rebac.W008")
            with warning if mode == "raise" else nullcontext():
                rows = rows.on_field_deny(mode)
        rows = joined_cte(rows)
        if consumer in {"list", "first"}:
            found = list(rows) if consumer == "list" else [rows.first()]
            assert [row.pk for row in found] == [1]
            for row in found:
                assert ("label" in redacted_fields(row)) == gated
                assert ("label" in omitted_fields(row)) == (gated and mode == "omit")
                if not (gated and mode == "omit"):
                    assert row.label == (None if gated else "doc-1")
        elif consumer == "values":
            assert list(rows.values_list("pk", flat=True)) == [1]
        elif consumer == "aggregate":
            assert rows.aggregate(total=Count("pk")) == {"total": 1}
        elif consumer == "str":
            assert str(rows.values("pk").query)
        else:
            sql, params = rows.values("pk").query.sql_with_params()
            with connection.cursor() as cursor:
                cursor.execute(sql, params)
                assert cursor.fetchall() == [(1,)]


@pytest.mark.contract("ENF.field-projection-refused", "SURF.embedded-same-rows")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
def test_joined_cte_body_still_refuses_gated_projection(stored_query_world, settings, mode):
    settings.REBAC_FIELD_READ_MODE = mode
    SchemaPermission.objects.create(
        definition=SchemaDefinition.objects.get(resource_type="spec/doc"),
        name="read__label",
        expression="nil",
    )
    rows = joined_cte(Doc.objects.with_actor(ACTOR), fields=("pk", "label"))
    # The outer projection only asks for pk. The CTE's own label projection
    # must still be guarded when that body compiles into the joined statement.
    with pytest.raises(PermissionDenied, match=r"Cannot project gated field.*read__label"):
        rows.values("pk").query.sql_with_params()


def gate(resource_type, name):
    SchemaPermission.objects.create(
        definition=SchemaDefinition.objects.get(resource_type=resource_type),
        name=name,
        expression="nil",
    )


def consume_rows(rows, consumer):
    if consumer == "list":
        return [row.pk for row in rows]
    if consumer == "values":
        return list(rows.values_list("pk", flat=True))
    if consumer == "first":
        return rows.first()
    if consumer == "count":
        return rows.count()
    if consumer == "exists":
        return rows.exists()
    if consumer == "aggregate":
        return rows.aggregate(total=Count("pk"))
    if consumer == "str":
        return str(rows.values("pk").query)
    assert consumer == "sql_with_params"
    return rows.values("pk").query.sql_with_params()


CONDITION_CONSUMERS = (
    "list",
    "values",
    "first",
    "count",
    "exists",
    "aggregate",
    "str",
    "sql_with_params",
)


JOIN_FIELD_SCHEMA = """
definition auth/user {}
definition spec/folder {
    permission read = authenticated
}
definition spec/doc {
    relation reader: auth/user
    permission read = reader
    permission read__folder = nil
}
"""


@pytest.fixture
def join_field_world():
    with security_world(JOIN_FIELD_SCHEMA):
        with system_context(reason="join field fixture"):
            Folder.objects.create(pk=1)
            Folder.objects.create(pk=2, parent_id=1)
            Folder.objects.create(pk=3, parent_id=2)
            Doc.objects.create(pk=1, folder_id=1)
            Doc.objects.create(pk=2, folder_id=2)
        write_relationships([RelationshipTuple(ObjectRef("spec/doc", "1"), "reader", ACTOR)])
        yield


def move_join_doc(folder):
    with system_context(reason="move join field fixture"):
        Doc.objects.filter(pk=1).update(folder_id=folder)


@pytest.mark.contract("ENF.field-clause-refused", "SURF.embedded-same-rows")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
@pytest.mark.parametrize("consumer", CONDITION_CONSUMERS)
@pytest.mark.parametrize("path", ["forward", "reverse", "two_hop", "cte", "outer_cte", "filtered"])
def test_relation_join_clauses_read_keys(join_field_world, settings, mode, consumer, path):
    settings.REBAC_FIELD_READ_MODE = mode
    for folder in (1, 2):
        move_join_doc(folder)
        # Every traversal must refuse exactly as the direct key filter does,
        # whether the predicate would match this particular row or not.
        with pytest.raises(PermissionDenied, match=r"gated field.*read__folder.*Doc"):
            consume_rows(Doc.objects.with_actor(ACTOR).filter(folder=2), consumer)
        with pytest.raises(PermissionDenied, match=r"gated field.*read__folder.*Doc"):
            rows = Doc.objects.with_actor(ACTOR)
            if path == "forward":
                rows = rows.filter(folder__parent__isnull=False)
            elif path == "reverse":
                rows = Folder.objects.with_actor(ACTOR).filter(doc__pk=1)
            elif path == "two_hop":
                rows = rows.filter(folder__parent__parent__isnull=True)
            elif path == "filtered":
                rows = rows.alias(
                    chosen=FilteredRelation("folder", condition=Q(folder__parent__isnull=False))
                ).filter(chosen__pk__isnull=False)
            else:
                rows = condition_join(
                    rows, {"folder__parent__isnull": False}, outer=path == "outer_cte"
                )
            consume_rows(rows, consumer)
        # Exclude's correlated statement part must use the same ownership.
        with pytest.raises(PermissionDenied, match="read__folder"):
            consume_rows(Folder.objects.with_actor(ACTOR).exclude(doc__pk=1), consumer)


@pytest.mark.contract("ENF.field-clause-refused", "ENF.field-ordering-as-django")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
def test_relation_join_ordering_reads_keys(join_field_world, settings, mode):
    settings.REBAC_FIELD_READ_MODE = mode
    for consumer in CONDITION_CONSUMERS:
        for name in ("folder", "folder__parent", "folder__parent__parent"):
            rows = Doc.objects.with_actor(ACTOR).order_by(name, "pk")
            if consumer in {"count", "aggregate"}:
                rows = rows[:1]  # These operations preserve a sliced query's ordering.
            if consumer == "exists":
                assert rows.exists()  # Existence drops ordering, including its joins.
            else:
                with pytest.raises(PermissionDenied, match="read__folder"):
                    consume_rows(rows, consumer)


@pytest.mark.contract("ENF.field-clause-refused", "SURF.embedded-same-rows")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
@pytest.mark.parametrize("shape", ["exclude", "group", "distinct", "exists", "in", "outerref"])
def test_relation_join_derived_clauses_read_keys(join_field_world, settings, mode, shape):
    settings.REBAC_FIELD_READ_MODE = mode
    for name in ("folder", "folder__parent"):
        with pytest.raises(PermissionDenied, match="read__folder"):
            rows = Doc.objects.with_actor(ACTOR)
            if shape == "exclude":
                list(rows.exclude(**{f"{name}__isnull": False}))
            elif shape == "group":
                rows.values(name).annotate(total=Count("pk")).count()
            elif shape == "distinct":
                rows.distinct(name).query.sql_with_params()
            elif shape == "exists":
                list(Folder._base_manager.filter(Exists(rows.filter(**{f"{name}__isnull": False}))))
            elif shape == "in":
                list(
                    Doc._base_manager.filter(
                        pk__in=rows.filter(**{f"{name}__isnull": False}).values("pk")
                    )
                )
            else:
                # Only the outer query's path reads the gated key; the nested
                # base-manager query is intentionally unscoped.
                inner = Folder._base_manager.filter(pk=OuterRef(name))
                list(rows.filter(Exists(inner)))


@pytest.mark.contract("ENF.field-projection-refused", "ENF.field-annotation-refused")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
@pytest.mark.parametrize(
    "consumer",
    [
        "values",
        "values_list",
        "first",
        "annotation",
        "aggregate",
        "count",
        "exists",
        "str",
        "sql_with_params",
    ],
)
def test_relation_join_projection_reads_keys(join_field_world, settings, mode, consumer):
    settings.REBAC_FIELD_READ_MODE = mode
    for folder in (1, 2):
        move_join_doc(folder)
        for model, name in (
            (Doc, "folder"),
            (Doc, "folder__parent"),
            (Doc, "folder__parent__parent"),
            (Folder, "doc__pk"),
        ):
            with pytest.raises(PermissionDenied, match="read__folder"):
                rows = model.objects.with_actor(ACTOR)
                if consumer == "values_list":
                    list(rows.values_list("pk", name))
                elif consumer == "annotation":
                    list(rows.annotate(key=F(name)))
                elif consumer == "aggregate":
                    rows.aggregate(total=Count(name))
                else:
                    selected = rows.values("pk", name)
                    if consumer == "values":
                        list(selected)
                    elif consumer == "first":
                        selected.first()
                    elif consumer in {"count", "exists"}:
                        getattr(selected.distinct(), consumer)()
                    elif consumer == "str":
                        str(selected.query)
                    else:
                        selected.query.sql_with_params()
        instance = Doc.objects.with_actor(ACTOR).get(pk=1)
        assert instance.folder_id is None and instance.folder is None
        assert redacted_fields(instance) == {"folder"}
        assert omitted_fields(instance) == ({"folder"} if mode == "omit" else set())


@pytest.mark.contract(
    "ENF.field-projection-refused", "ENF.field-omit", "ENF.field-all-rows-not-refused"
)
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
@pytest.mark.parametrize(
    "loader",
    ["select_related", "rebac_select_related", "prefetch_related", "rebac_prefetch_related"],
)
def test_relation_join_loading_hides_related_identity(join_field_world, settings, mode, loader):
    settings.REBAC_FIELD_READ_MODE = mode
    move_join_doc(2)
    # A scalar has nowhere to carry instance redaction.
    with pytest.raises(PermissionDenied, match="read__folder"):
        list(Doc.objects.with_actor(ACTOR).values("folder__parent"))
    row = getattr(Doc.objects.with_actor(ACTOR), loader)("folder__parent").get(pk=1)
    assert row.folder_id is None and row.folder is None
    assert omitted_fields(row) == ({"folder"} if mode == "omit" else set())

    # An intermediate instance loaded by a join must redact its own key too.
    nested_schema = JOIN_FIELD_SCHEMA.replace(
        "permission read__folder = nil", "permission read__folder = reader"
    ).replace(
        "permission read = authenticated",
        "permission read = authenticated\npermission read__parent = nil",
    )
    install_schema(nested_schema)
    rows = Doc.objects.with_actor(ACTOR)
    if loader == "prefetch_related":
        # Forward prefetch uses the base manager unless given a scoped queryset.
        rows = rows.prefetch_related(
            Prefetch("folder", queryset=Folder.objects.with_actor(ACTOR).prefetch_related("parent"))
        )
    else:
        rows = getattr(rows, loader)("folder__parent")
    row = rows.get(pk=1)
    assert row.folder_id == 2 and row.folder.pk == 2
    assert row.folder.parent_id is None and row.folder.parent is None
    assert redacted_fields(row.folder) == {"parent"}

    # The per-row reader grant allows instance loading; scalar traversal is
    # still refused, exactly like reading folder directly, under existing rules.
    for name in ("folder", "folder__parent"):
        with pytest.raises(PermissionDenied, match="read__folder"):
            list(Doc.objects.with_actor(ACTOR).values(name))
    install_schema(JOIN_FIELD_SCHEMA.replace("permission read__folder = nil", ""))
    row = getattr(Doc.objects.with_actor(ACTOR), loader)("folder__parent").get(pk=1)
    assert row.folder.pk == 2 and row.folder.parent.pk == 1


@pytest.mark.contract("ENF.field-clause-refused", "ENF.field-all-rows-not-refused")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
def test_relation_join_readable_and_scope_subqueries(join_field_world, settings, mode):
    settings.REBAC_FIELD_READ_MODE = mode
    move_join_doc(2)
    with pytest.raises(PermissionDenied, match="read__folder"):
        list(Doc.objects.with_actor(ACTOR).filter(folder__parent=1))
    for gate in (
        "",
        "permission reader_of_key = authenticated\npermission read__folder = reader_of_key",
    ):
        install_schema(JOIN_FIELD_SCHEMA.replace("permission read__folder = nil", gate))
        rows = Doc.objects.with_actor(ACTOR).filter(folder__parent=1)
        assert list(rows.values_list("pk", "folder__parent")) == [(1, 1)]
        assert rows.count() == 1 and rows.exists()
        assert list(rows.order_by("folder__parent").values_list("pk", flat=True)) == [1]
        assert list(
            condition_join(rows, {"folder__parent": 1}, outer=False).values_list("pk", flat=True)
        ) == [1]

    # The scope itself may read the hidden key through a field-backed arrow;
    # only caller expressions are inspected, never scope/fence subqueries.
    install_schema("""
definition auth/user {}
definition spec/folder { permission read = authenticated }
definition spec/doc {
    relation folder: spec/folder // rebac:field=folder
    permission read = folder->read
    permission read__folder = nil
}
""")
    assert list(Doc.objects.with_actor(ACTOR).order_by("pk").values_list("pk", flat=True)) == [1, 2]
    assert Doc.objects.with_actor(ACTOR).count() == 2


@pytest.mark.contract("ENF.field-omit", "ENF.field-raise-degrades")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
def test_relation_join_async_loading_hides_intermediate_key(join_field_world, settings, mode):
    settings.REBAC_FIELD_READ_MODE = mode
    move_join_doc(2)
    install_schema(
        JOIN_FIELD_SCHEMA.replace(
            "permission read__folder = nil", "permission read__folder = reader"
        ).replace(
            "permission read = authenticated",
            "permission read = authenticated\npermission read__parent = nil",
        )
    )

    async def read():
        return [
            row
            async for row in Doc.objects.with_actor(ACTOR)
            .select_related("folder__parent")
            .aiterator(chunk_size=1)
        ]

    (row,) = async_to_sync(read)()
    assert row.folder.pk == 2
    assert row.folder.parent_id is None and row.folder.parent is None
    assert omitted_fields(row.folder) == ({"parent"} if mode == "omit" else set())

    # Synchronous chunks retain the actor at iterator() call time, even when
    # the consumer advances them outside that actor's ambient bracket.
    with actor_context(ACTOR):
        chunks = Doc.objects.select_related("folder__parent").iterator(chunk_size=1)
    (row,) = list(chunks)
    assert row.folder.pk == 2
    assert row.folder.parent_id is None and row.folder.parent is None


@pytest.mark.contract("ENF.field-clause-refused", "ENF.field-projection-refused")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
@pytest.mark.parametrize("field", ["object_id", "content_type"])
@pytest.mark.parametrize("consumer", CONDITION_CONSUMERS)
def test_generic_relation_join_reads_both_keys(settings, mode, field, consumer):
    settings.REBAC_FIELD_READ_MODE = mode
    schema = f"""
definition auth/user {{}}
definition writes/shelf {{ permission read = authenticated }}
definition writes/attachment {{
    permission read = authenticated
    permission read__{field} = nil
}}
"""
    with security_world(schema):
        with system_context(reason="generic join fixture"):
            shelf = WriteShelf.objects.create(pk=1)
            content_type = ContentType.objects.get_for_model(WriteShelf)
            WriteAttachment.objects.create(pk=1, content_type=content_type, object_id=shelf.pk)
        key = 1 if field == "object_id" else content_type.pk
        with pytest.raises(PermissionDenied, match=f"read__{field}"):
            consume_rows(WriteAttachment.objects.with_actor(ACTOR).filter(**{field: key}), consumer)
        with pytest.raises(PermissionDenied, match=f"read__{field}"):
            consume_rows(WriteShelf.objects.with_actor(ACTOR).filter(attachments__pk=1), consumer)
        with pytest.raises(PermissionDenied, match=f"read__{field}"):
            list(WriteShelf.objects.with_actor(ACTOR).values("attachments__pk"))
        install_schema(schema.replace(f"permission read__{field} = nil", ""))
        assert list(
            WriteShelf.objects.with_actor(ACTOR)
            .filter(attachments__pk=1)
            .values_list("pk", flat=True)
        ) == [1]


@pytest.mark.contract("ENF.field-omit", "ENF.field-raise-degrades")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
@pytest.mark.parametrize("consumer", ["list", "iterator", "aiterator"])
def test_relation_join_prefetch_alias_hides_key(join_field_world, settings, mode, consumer):
    settings.REBAC_FIELD_READ_MODE = mode
    rows = Doc.objects.with_actor(ACTOR).prefetch_related(
        Prefetch("folder", queryset=Folder.objects.with_actor(ACTOR), to_attr="loaded_folder")
    )
    if consumer == "aiterator":

        async def read():
            return [row async for row in rows.aiterator(chunk_size=1)]

        found = async_to_sync(read)()
    else:
        found = list(rows.iterator(chunk_size=1) if consumer == "iterator" else rows)
    (row,) = found
    assert row.folder_id is None and row.folder is None
    assert row.loaded_folder is None
    assert omitted_fields(row) == ({"folder"} if mode == "omit" else set())
    install_schema(JOIN_FIELD_SCHEMA.replace("permission read__folder = nil", ""))
    visible = (
        Doc.objects.with_actor(ACTOR)
        .prefetch_related(
            Prefetch("folder", queryset=Folder.objects.with_actor(ACTOR), to_attr="loaded_folder")
        )
        .get(pk=1)
    )
    assert visible.loaded_folder.pk == visible.folder_id == 1
    install_schema(
        JOIN_FIELD_SCHEMA.replace(
            "permission read__folder = nil", "permission read__folder = reader"
        ).replace(
            "permission read = authenticated",
            "permission read = authenticated\npermission read__parent = nil",
        )
    )
    move_join_doc(2)
    nested = (
        Doc.objects.with_actor(ACTOR)
        .select_related("folder")
        .prefetch_related(
            Prefetch(
                "folder__parent", queryset=Folder.objects.with_actor(ACTOR), to_attr="loaded_parent"
            )
        )
        .get(pk=1)
    )
    assert nested.folder.pk == 2 and nested.folder.loaded_parent is None


@pytest.mark.contract("ENF.field-clause-refused", "ENF.field-projection-refused")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
@pytest.mark.parametrize("direction", ["forward", "reverse"])
@pytest.mark.parametrize("field", ["collection", "folder"])
@pytest.mark.parametrize("consumer", CONDITION_CONSUMERS)
def test_m2m_join_reads_concrete_through_keys(settings, mode, direction, field, consumer):
    settings.REBAC_FIELD_READ_MODE = mode
    schema = """
definition auth/user {}
definition spec/folder { permission read = authenticated }
definition spec/fieldcollection {
    permission read = authenticated
}
definition spec/fieldlink { permission read = authenticated }
"""
    with security_world(schema):
        with system_context(reason="many-to-many join fixture"):
            folder = Folder.objects.create(pk=1)
            collection = FieldCollection.objects.create(pk=1)
            FieldLink.objects.create(pk=1, collection=collection, folder=folder)
        # Ordinary prefetch remains usable before the through key is gated.
        row = (
            FieldCollection.objects.with_actor(ACTOR)
            .prefetch_related(Prefetch("folders", queryset=Folder.objects.with_actor(ACTOR)))
            .get(pk=1)
        )
        assert [folder.pk for folder in row.folders.all()] == [1]
        install_schema(
            schema.replace(
                "definition spec/fieldlink { permission read = authenticated }",
                f"definition spec/fieldlink {{ permission read = authenticated\npermission read__{field} = nil }}",
            )
        )
        if direction == "forward":
            model, lookup, value = FieldCollection, "folders__parent__isnull", True
            projected = "folders__parent"
        else:
            model, lookup, value = Folder, "field_collections__label", "collection"
            projected = "field_collections__label"
        with pytest.raises(PermissionDenied, match=f"read__{field}"):
            consume_rows(FieldLink.objects.with_actor(ACTOR).filter(**{field: 1}), consumer)
        with pytest.raises(PermissionDenied, match=f"read__{field}"):
            consume_rows(model.objects.with_actor(ACTOR).filter(**{lookup: value}), consumer)
        with pytest.raises(PermissionDenied, match=f"read__{field}"):
            list(model.objects.with_actor(ACTOR).values(projected))


def condition_join(rows, lookup, *, outer):
    # The CTE body reads nothing protected; only the join condition does.
    cte = CTE(Doc._base_manager.values("pk"), name="condition_join_docs")
    join_type = {"_join_type": LOUTER} if outer else {}
    return with_cte(cte, select=cte.join(rows, pk=cte.col.pk, **lookup, **join_type))


def consume_review_rows(rows, consumer):
    if consumer == "iterator":
        return list(rows.iterator(chunk_size=1))
    if consumer == "aiterator":

        async def read():
            return [row async for row in rows.aiterator(chunk_size=1)]

        return async_to_sync(read)()
    if consumer == "list":
        return list(rows)
    if consumer == "values":
        return list(rows.values("pk"))
    if consumer == "paginator":
        return Paginator(rows.order_by("pk"), 10).count
    if consumer == "str":
        return str(rows.query)
    if consumer == "sql_with_params":
        return rows.query.sql_with_params()
    if consumer == "aggregate":
        return rows.aggregate(total=Count("pk"))
    return getattr(rows, consumer)()


@pytest.mark.contract("ENF.field-clause-refused", "ENF.field-projection-refused")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
@pytest.mark.parametrize("gate_on", ["source", "target"])
@pytest.mark.parametrize("loader", ["select_related", "rebac_select_related"])
@pytest.mark.parametrize(
    "consumer", ["list", "first", "iterator", "aiterator", "str", "sql_with_params"]
)
def test_join_review_filtered_selection_checks_condition(
    join_field_world, settings, mode, gate_on, loader, consumer
):
    settings.REBAC_FIELD_READ_MODE = mode
    if gate_on == "target":
        install_schema(
            JOIN_FIELD_SCHEMA.replace("permission read__folder = nil", "").replace(
                "permission read = authenticated",
                "permission read = authenticated\npermission read__parent = nil",
            )
        )
    lookup = {"folder__pk__isnull": False} if gate_on == "source" else {"folder__parent": 1}
    expected = "read__folder" if gate_on == "source" else "read__parent"
    for folder in (1, 2):
        move_join_doc(folder)
        rows = getattr(
            Doc.objects.with_actor(ACTOR)
            .filter(pk=1)
            .annotate(chosen=FilteredRelation("folder", condition=Q(**lookup))),
            loader,
        )("chosen")
        with pytest.raises(PermissionDenied, match=expected):
            consume_review_rows(rows, consumer)
        # These consumers discard select_related, so no filtered join remains.
        assert rows.count() == 1
        assert rows.aggregate(total=Count("pk")) == {"total": 1}
        assert rows.exists()
        with pytest.raises(PermissionDenied, match=expected):
            list(rows.values("chosen__pk"))


@pytest.mark.contract("ENF.field-omit", "ENF.field-projection-refused")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
@pytest.mark.parametrize("loader", ["select_related", "rebac_select_related"])
@pytest.mark.parametrize("consumer", ["list", "iterator", "aiterator"])
def test_join_review_filtered_alias_instance_redaction(
    join_field_world, settings, mode, loader, consumer, django_assert_num_queries
):
    settings.REBAC_FIELD_READ_MODE = mode
    move_join_doc(2)

    def rows(path="chosen"):
        return getattr(
            Doc.objects.with_actor(ACTOR)
            .filter(pk=1)
            .annotate(chosen=FilteredRelation("folder", condition=Q())),
            loader,
        )(path)

    (row,) = consume_review_rows(rows(), consumer)
    with django_assert_num_queries(0):
        assert row.folder_id is None and row.chosen is None
        assert omitted_fields(row) == ({"folder"} if mode == "omit" else set())
    install_schema(
        JOIN_FIELD_SCHEMA.replace(
            "permission read__folder = nil", "permission read__folder = reader"
        ).replace(
            "permission read = authenticated",
            "permission read = authenticated\npermission read__parent = nil",
        )
    )
    (row,) = consume_review_rows(rows("chosen__parent"), consumer)
    with django_assert_num_queries(0):
        assert row.chosen.pk == row.folder_id == 2
        assert row.chosen.parent_id is None and row.chosen.parent is None
        assert "parent" in redacted_fields(row.chosen)


@pytest.mark.contract("ENF.field-projection-refused")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
def test_join_review_multihop_filtered_alias(join_field_world, settings, mode):
    settings.REBAC_FIELD_READ_MODE = mode
    move_join_doc(2)
    with pytest.raises(PermissionDenied, match="read__folder"):
        list(
            Doc.objects.with_actor(ACTOR)
            .annotate(far=FilteredRelation("folder__parent", condition=Q()))
            .select_related("far")
        )


@pytest.mark.contract("ENF.field-omit", "ENF.field-all-rows-not-refused")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
@pytest.mark.parametrize("consumer", ["list", "iterator", "aiterator"])
def test_join_review_native_bypass_keeps_its_decision(join_field_world, settings, mode, consumer):
    settings.REBAC_FIELD_READ_MODE = mode
    move_join_doc(2)
    install_schema(
        JOIN_FIELD_SCHEMA.replace("permission read__folder = nil", "").replace(
            "permission read = authenticated",
            "relation field_reader: auth/user\npermission read = authenticated\n"
            "permission read__parent = field_reader",
        )
    )
    write_relationships([RelationshipTuple(ObjectRef("spec/folder", "2"), "field_reader", ACTOR)])
    ambient = SubjectRef.of("auth/user", "2")
    # Native joins use the root decision. The explicitly guarded loader keeps
    # its older, separate relation scope; a root sudo pin does not cover it.
    with actor_context(ambient):
        for strategy in ("sudo", "system_context", "block", "with_actor"):
            for loader in ("select_related", "rebac_select_related", "prefetch_related"):
                bracket = (
                    system_context(reason="review block") if strategy == "block" else nullcontext()
                )
                with bracket:
                    rows = Doc.objects.filter(pk=1)
                    if strategy in {"sudo", "system_context"}:
                        rows = getattr(rows, strategy)(reason="review bypass")
                    elif strategy == "with_actor":
                        rows = rows.with_actor(ACTOR)
                    (row,) = consume_review_rows(getattr(rows, loader)("folder"), consumer)
                    hidden = loader == "rebac_select_related" and strategy in {
                        "sudo",
                        "system_context",
                    }
                    assert row.folder.parent_id == (None if hidden else 1)
                    assert ("parent" in redacted_fields(row.folder)) == hidden


@pytest.fixture
def join_review_world(join_field_world):
    schema = (
        JOIN_FIELD_SCHEMA
        + """
definition spec/fieldcollection { permission read = authenticated }
definition spec/fieldlink {
    permission read = authenticated
    permission read__folder = nil
}
definition writes/shelf { permission read = authenticated }
definition writes/attachment {
    permission read = authenticated
    permission read__object_id = nil
}
"""
    )
    install_schema(schema)
    with system_context(reason="review FROM fixture"):
        for key in (1, 2):
            FieldCollection.objects.create(pk=key)
            FieldLink.objects.create(pk=key, collection_id=key, folder_id=key)
            WriteShelf.objects.create(pk=key)
            WriteAttachment.objects.create(
                pk=key, content_type=ContentType.objects.get_for_model(WriteShelf), object_id=key
            )
    return schema


@pytest.mark.contract("ENF.field-clause-refused", "SURF.evaluation-forms")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
@pytest.mark.parametrize("shape", ["reverse", "generic", "m2m"])
@pytest.mark.parametrize(
    "consumer", ["list", "values", "count", "aggregate", "paginator", "exists", "str"]
)
def test_join_review_live_from_join_reads_key(join_review_world, settings, mode, shape, consumer):
    settings.REBAC_FIELD_READ_MODE = mode
    model, path, gate_name = {
        "reverse": (Folder, "doc__pk", "folder"),
        "generic": (WriteShelf, "attachments__pk", "object_id"),
        "m2m": (Folder, "field_collections__label", "folder"),
    }[shape]
    for masked in (False, True):
        rows = model.objects.with_actor(ACTOR)
        rows = rows.annotate(unused=F(path)).values("pk") if masked else rows.alias(unused=F(path))
        with pytest.raises(PermissionDenied, match=f"read__{gate_name}"):
            consume_review_rows(rows, consumer)
    # Retained annotation joins must have the same count/aggregate rule.
    with pytest.raises(PermissionDenied, match=f"read__{gate_name}"):
        model.objects.with_actor(ACTOR).annotate(unused=F(path)).count()
    install_schema(
        join_review_world.replace("permission read__folder = nil", "").replace(
            "permission read__object_id = nil", ""
        )
    )
    consume_review_rows(model.objects.with_actor(ACTOR).alias(unused=F(path)), consumer)


@pytest.mark.contract("ENF.field-omit", "SURF.evaluation-forms")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
@pytest.mark.parametrize(
    "consumer", ["list", "values", "count", "aggregate", "paginator", "exists", "str"]
)
def test_join_rereview_nonnull_unused_join_preserves_rows(
    join_review_world, settings, mode, consumer
):
    """Replace the 21 inner-join cases: a non-null to-one join preserves rows."""
    settings.REBAC_FIELD_READ_MODE = mode
    for masked in (False, True):
        rows = FieldLink.objects.with_actor(ACTOR)
        rows = (
            rows.annotate(unused=F("folder__parent")).values("pk")
            if masked
            else rows.alias(unused=F("folder__parent"))
        )
        assert consume_review_rows(rows, consumer)
    assert FieldLink.objects.with_actor(ACTOR).annotate(unused=F("folder__parent")).count() == 2
    with pytest.raises(PermissionDenied, match="read__folder"):
        list(FieldLink.objects.with_actor(ACTOR).values("folder__parent"))


def to_one_loading_schema(gate):
    field = f"permission read__folder = {gate}" if gate else ""
    return f"""
definition auth/user {{}}
definition spec/folder {{ permission read = authenticated }}
definition spec/fieldcollection {{ permission read = authenticated }}
definition spec/fieldlink {{
    relation reader: auth/user
    permission read = authenticated
    permission write = authenticated
    {field}
}}
definition spec/doc {{
    relation reader: auth/user
    permission read = authenticated
    permission write = authenticated
    {field}
}}
"""


@pytest.fixture
def to_one_loading_world():
    with security_world(to_one_loading_schema("")):
        with system_context(reason="to-one loading fixture"):
            for key in (1, 2):
                Folder.objects.create(pk=key)
                FieldCollection.objects.create(pk=key)
                FieldLink.objects.create(pk=key, collection_id=1, folder_id=key)
                Doc.objects.create(pk=key, folder_id=key)
            Doc.objects.create(pk=3)
        write_relationships(
            [
                RelationshipTuple(ObjectRef(resource_type, "1"), "reader", ACTOR)
                for resource_type in ("spec/fieldlink", "spec/doc")
            ]
        )
        yield


@pytest.mark.contract("ENF.field-omit", "ENF.field-all-rows-not-refused")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
@pytest.mark.parametrize("gate", ["nil", "reader", "authenticated", ""])
@pytest.mark.parametrize("nullable", [False, True])
@pytest.mark.parametrize("consumer", ["list", "iterator", "aiterator", "page"])
def test_join_rereview_to_one_loading_redacts_per_row(
    to_one_loading_world, settings, mode, gate, nullable, consumer, django_assert_num_queries
):
    settings.REBAC_FIELD_READ_MODE = mode
    install_schema(to_one_loading_schema(gate))
    model = Doc if nullable else FieldLink
    loaders = ("select_related", "rebac_select_related") + (() if nullable else ("all",))
    for loader in loaders:
        rows = model.objects.with_actor(ACTOR).order_by("pk")
        if loader == "all":
            with pytest.warns(RemovedInDjango2028Warning, match="select_related"):
                rows = rows.select_related()
        else:
            rows = getattr(rows, loader)("folder")
        loaded = (
            list(Paginator(rows, 10).page(1).object_list)
            if consumer == "page"
            else consume_review_rows(rows, consumer)
        )
        assert [row.pk for row in loaded] == ([1, 2, 3] if nullable else [1, 2])
        with django_assert_num_queries(0):
            for row in loaded:
                denied = gate == "nil" or (gate == "reader" and row.pk != 1)
                expected = None if denied or row.pk == 3 else row.pk
                assert row.folder_id == expected
                assert getattr(getattr(row, "folder", None), "pk", None) == expected
                assert ("folder" in redacted_fields(row)) == denied
                assert ("folder" in omitted_fields(row)) == (denied and mode == "omit")


@pytest.mark.contract("ENF.field-omit", "SURF.explain-same-scope", "SURF.evaluation-forms")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
@pytest.mark.parametrize("nullable", [False, True])
def test_join_rereview_to_one_loading_consumers(to_one_loading_world, settings, mode, nullable):
    settings.REBAC_FIELD_READ_MODE = mode
    model = Doc if nullable else FieldLink
    for gate in ("nil", "reader", "authenticated", ""):
        install_schema(to_one_loading_schema(gate))
        for loader in ("select_related", "rebac_select_related"):
            rows = getattr(model.objects.with_actor(ACTOR).filter(pk=1), loader)("folder")
            assert rows.count() == 1
            assert rows.exists()
            assert rows.aggregate(total=Count("pk")) == {"total": 1}
            assert rows.explain()
            assert rows.get().folder_id == (None if gate == "nil" else 1)
            assert rows.first().folder_id == (None if gate == "nil" else 1)
            assert rows.update(**({"label": "updated"} if nullable else {"collection_id": 2})) == 1


@pytest.mark.contract("ENF.field-omit", "ENF.field-all-rows-not-refused")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
@pytest.mark.parametrize("loader", ["select_related", "rebac_select_related"])
@pytest.mark.parametrize("consumer", ["list", "iterator", "aiterator"])
def test_join_rereview_reverse_alias_presence(
    join_field_world, settings, mode, loader, consumer, django_assert_num_queries
):
    settings.REBAC_FIELD_READ_MODE = mode
    schema = (
        JOIN_FIELD_SCHEMA
        + """
definition spec/folderprofile {
    relation reader: auth/user
    permission read = authenticated
    permission read__folder = nil
}
"""
    )
    install_schema(schema)
    with system_context(reason="reverse filtered alias fixture"):
        FolderProfile.objects.create(pk=1, folder_id=1)
        FolderProfile.objects.create(pk=2, folder_id=3)
    write_relationships([RelationshipTuple(ObjectRef("spec/folderprofile", "1"), "reader", ACTOR)])
    for gate in ("nil", "reader", "authenticated"):
        install_schema(schema.replace("read__folder = nil\n}", f"read__folder = {gate}\n}}"))
        for placement in (1, 2):
            with system_context(reason="move reverse filtered alias"):
                FolderProfile.objects.filter(pk=1).update(folder_id=placement)
            rows = getattr(
                Folder.objects.with_actor(ACTOR)
                .annotate(chosen=FilteredRelation("profile", condition=Q()))
                .order_by("pk"),
                loader,
            )("chosen")
            loaded = consume_review_rows(rows, consumer)
            with django_assert_num_queries(0):
                for row in loaded:
                    assert hasattr(row, "chosen")
                    expected = (
                        1
                        if row.pk == placement and gate != "nil"
                        else 2
                        if row.pk == 3 and gate == "authenticated"
                        else None
                    )
                    assert getattr(row.chosen, "pk", None) == expected
    # Enforcement disabled for this read: retain Django's ordinary alias shape.
    settings.REBAC_FIELD_READ_MODE = "allow"
    install_schema(schema)
    rows = (
        Folder.objects.with_actor(ACTOR)
        .annotate(chosen=FilteredRelation("profile", condition=Q()))
        .select_related("chosen")
        .order_by("pk")
    )
    assert [(row.pk, hasattr(row, "chosen")) for row in rows] == [(1, False), (2, True), (3, True)]


@pytest.mark.contract("ENF.field-omit", "ENF.field-all-rows-not-refused")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
@pytest.mark.parametrize("consumer", ["list", "iterator", "aiterator"])
def test_join_rereview_mixed_loaders_keep_separate_decisions(settings, mode, consumer):
    settings.REBAC_FIELD_READ_MODE = mode
    schema = """
definition auth/user {}
definition spec/folder {
    permission read = authenticated
    permission read__parent = nil
}
definition spec/doc {
    relation reader: auth/user
    permission read = authenticated
    permission read__label = reader
}
"""
    with security_world(schema):
        with system_context(reason="mixed loaders fixture"):
            Folder.objects.create(pk=1)
            Folder.objects.create(pk=2, parent_id=1)
            Doc.objects.create(pk=1, label="parent-label")
            Doc.objects.create(pk=2, folder_id=2, parent_id=1, label="child")
        write_relationships([RelationshipTuple(ObjectRef("spec/doc", "1"), "reader", ACTOR)])
        with actor_context(SubjectRef.of("auth/user", "2")):
            for strategy in ("sudo", "system_context", "block", "with_actor"):
                bracket = (
                    system_context(reason="mixed loaders block")
                    if strategy == "block"
                    else nullcontext()
                )
                with bracket:
                    rows = Doc.objects.filter(pk=2)
                    if strategy in {"sudo", "system_context"}:
                        rows = getattr(rows, strategy)(reason="mixed loaders bypass")
                    elif strategy == "with_actor":
                        rows = rows.with_actor(ACTOR)
                    rows = rows.rebac_select_related("folder").select_related("parent")
                    (row,) = consume_review_rows(rows, consumer)
                    assert row.parent.label == "parent-label"
                    assert "label" not in redacted_fields(row.parent)
                    assert row.folder.parent_id == (1 if strategy == "block" else None)
                    assert ("parent" in redacted_fields(row.folder)) == (strategy != "block")
                    assert row.label == (None if strategy == "with_actor" else "child")


@pytest.mark.contract("ENF.field-clause-refused", "ENF.field-subquery")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
@pytest.mark.parametrize("lookup", ["doc__pk", "doc__folder", "folder__doc__pk"])
@pytest.mark.parametrize("consumer", ["list", "count"])
def test_join_review_correlated_exclude_owns_its_parts(
    join_field_world, settings, mode, lookup, consumer
):
    settings.REBAC_FIELD_READ_MODE = mode
    with pytest.raises(PermissionDenied, match="read__folder"):
        inner = Folder.objects.with_actor(ACTOR).filter(pk=OuterRef("pk")).exclude(**{lookup: 1})
        consume_review_rows(Folder.objects.with_actor(ACTOR).filter(Exists(inner)), consumer)
    with pytest.raises(PermissionDenied, match="read__folder"):
        list(Folder.objects.with_actor(ACTOR).exclude(folder__doc__pk=1))
    # A genuinely independent bypass subquery still owns its own field reads.
    bypassed = (
        Folder.objects.sudo(reason="review subquery")
        .filter(pk=OuterRef("pk"))
        .exclude(**{lookup: 1})
    )
    consume_review_rows(Folder.objects.with_actor(ACTOR).filter(Exists(bypassed)), consumer)


@pytest.mark.contract("ENF.field-omit", "ENF.field-raise-degrades")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
@pytest.mark.parametrize("consumer", ["list", "iterator", "aiterator"])
@pytest.mark.parametrize("side", ["target-id", "target-type", "other-id", "other-type"])
def test_join_review_generic_prefetch_alias_uses_backing_fields(settings, mode, consumer, side):
    settings.REBAC_FIELD_READ_MODE = mode
    alternate = side.startswith("other")
    model = GenericEdge if alternate else WriteAttachment
    resource_type = "spec/genericedge" if alternate else "writes/attachment"
    lookup = "other" if alternate else "target"
    prefix = "other_" if alternate else ""
    key = prefix + ("object_id" if side.endswith("id") else "content_type")
    schema = f"""
definition auth/user {{}}
definition writes/shelf {{ permission read = authenticated }}
definition {resource_type} {{
    permission read = authenticated
    permission read__{key} = nil
}}
"""
    with security_world(schema):
        with system_context(reason="review GFK fixture"):
            shelf = WriteShelf.objects.create(pk=1)
            model.objects.create(
                pk=1,
                **{
                    prefix + "object_id": shelf.pk,
                    prefix + "content_type": ContentType.objects.get_for_model(WriteShelf),
                },
            )
        rows = model.objects.with_actor(ACTOR).prefetch_related(Prefetch(lookup, to_attr="loaded"))
        (row,) = consume_review_rows(rows, consumer)
        assert key in redacted_fields(row)
        assert row.loaded is None
        install_schema(schema.replace(f"permission read__{key} = nil", ""))
        assert (
            model.objects.with_actor(ACTOR)
            .prefetch_related(Prefetch(lookup, to_attr="loaded"))
            .get(pk=1)
            .loaded.pk
            == 1
        )


@pytest.mark.contract("ENF.field-projection-refused", "ENF.field-set-combination")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
def test_join_review_projection_uses_each_operand(join_field_world, settings, mode):
    settings.REBAC_FIELD_READ_MODE = mode
    rows = Doc.objects.with_actor(ACTOR)
    first = rows.values_list("pk", Value(None, output_field=BigIntegerField()))
    second = rows.values_list("pk", "folder__parent")
    with pytest.raises(PermissionDenied, match="read__folder"):
        list(first.union(second))


@pytest.mark.contract("ENF.field-projection-refused", "SURF.explain-same-scope")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
@pytest.mark.parametrize("field", ["folder", "folder__parent"])
def test_join_review_explain_checks_distinct_projection(join_field_world, settings, mode, field):
    settings.REBAC_FIELD_READ_MODE = mode
    options = {"analyze": True} if connection.vendor == "postgresql" else {}
    with pytest.raises(PermissionDenied, match="read__folder"):
        Doc.objects.with_actor(ACTOR).values(field).distinct().explain(**options)


@pytest.mark.contract("ENF.field-clause-refused", "SURF.embedded-same-rows")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
@pytest.mark.parametrize("condition", ["local", "related"])
@pytest.mark.parametrize("outer", [False, True])
@pytest.mark.parametrize("consumer", CONDITION_CONSUMERS)
def test_cte_join_condition_on_gated_field_is_refused(
    stored_query_world, settings, mode, condition, outer, consumer
):
    settings.REBAC_FIELD_READ_MODE = mode
    if condition == "local":
        gate("spec/doc", "read__label")
        lookup = {"label": "doc-1"}
    else:
        gate("spec/folder", "read__parent")
        lookup = {"folder__parent__isnull": True}
    refused = "Cannot filter or order by gated field"
    # A join condition is a clause the consumer reads, refused like filter().
    with pytest.raises(PermissionDenied, match=refused):
        consume_rows(Doc.objects.with_actor(ACTOR).filter(**lookup), consumer)
    rows = condition_join(Doc.objects.with_actor(ACTOR), lookup, outer=outer)
    with pytest.raises(PermissionDenied, match=refused):
        consume_rows(rows, consumer)


@pytest.mark.contract("SURF.embedded-same-rows")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
def test_cte_join_condition_on_readable_field_filters(stored_query_world, settings, mode):
    settings.REBAC_FIELD_READ_MODE = mode
    gate("spec/doc", "read__label")
    for guess, expected in ((1, [1]), (99, [])):
        rows = condition_join(Doc.objects.with_actor(ACTOR), {"folder_id": guess}, outer=False)
        assert consume_rows(rows, "values") == expected


@pytest.mark.contract("ENF.field-clause-refused")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
def test_cte_join_with_hand_written_selection_is_refused(stored_query_world, settings, mode):
    settings.REBAC_FIELD_READ_MODE = mode
    gate("spec/doc", "read__label")
    quote = connection.ops.quote_name
    column = f"{quote(Doc._meta.db_table)}.{quote('label')}"
    rows = joined_cte(Doc.objects.with_actor(ACTOR)).extra(select={"hand_written": column})
    with pytest.raises(PermissionDenied, match="hand-written SQL"):
        list(rows.values_list("pk", "hand_written"))


class RenderWaitingCompiler(Value):
    """Render a compiler created before the operation that evaluates this expression."""

    def __init__(self, waiting):
        super().__init__(True)
        self.waiting = waiting

    def as_sql(self, compiler, connection):
        self.waiting.as_sql()
        return super().as_sql(compiler, connection)


@pytest.mark.contract("CONS.scope-policy-snapshot", "ENF.field-projection-refused")
def test_enclosing_operation_outranks_a_waiting_compiler(stored_query_world, settings):
    settings.REBAC_FIELD_READ_MODE = "redact"
    backend().schema()
    waiting = (
        Doc.objects.with_actor(ACTOR)
        .values("pk", "label")
        .query.get_compiler(connection=connection)
    )
    publish_compile_policy("add_gate", notified=False)
    # The evaluation validates the published policy; the waiting compiler renders
    # inside it under that policy, not under the pin it took at creation.
    rows = Doc.objects.with_actor(ACTOR).annotate(probe=RenderWaitingCompiler(waiting))
    with pytest.raises(PermissionDenied, match="Cannot project gated field"):
        list(rows.values_list("pk", "probe"))


@pytest.mark.contract("CONS.scope-policy-snapshot", "SURF.evaluation-forms")
def test_async_iteration_validates_revision_once(stored_query_world, settings):
    settings.REBAC_FIELD_READ_MODE = "redact"
    backend().schema()
    _oracle, expected = stored_query_world
    rows = Doc.objects.with_actor(ACTOR).order_by("pk")

    async def collect():
        return [row.pk async for row in rows.aiterator(chunk_size=10)]

    with CaptureQueriesContext(connection) as captured:
        found = async_to_sync(collect)()
    assert {str(pk) for pk in found} == expected
    assert revision_reads(captured) == 1


@pytest.fixture
def unconstrained_world():

    schema = """
definition auth/user {}
definition spec/folder { permission read = authenticated }
definition spec/codedfolder { permission read = authenticated }
definition spec/coderef {
    relation reader: auth/user
    permission read = authenticated
    permission read__code = reader
}
definition spec/looseref {
    relation reader: auth/user
    permission read = authenticated
    permission read__folder = reader
}
"""
    with security_world(schema):
        with system_context(reason="unconstrained relation fixture"):
            Folder.objects.create(pk=1)
            CodedFolder.objects.create(pk=1, code="present")
            CodeRef.objects.create(pk=1, code="present")
            CodeRef.objects.create(pk=2, code="missing")
            LooseRef.objects.create(pk=1, folder_id=1)
            LooseRef.objects.create(pk=2, folder_id=999)
        write_relationships(
            [
                RelationshipTuple(ObjectRef(resource_type, "1"), "reader", ACTOR)
                for resource_type in ("spec/coderef", "spec/looseref")
            ]
        )
        yield schema


@pytest.mark.contract("ENF.unconstrained-to-one", "ENF.field-clause-refused")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
@pytest.mark.parametrize("kind", ["foreign-object", "foreign-key"])
@pytest.mark.parametrize("consumer", ["count", "exists", "list", "select-related"])
def test_unconstrained_to_one_cannot_test_hidden_keys(
    unconstrained_world, settings, mode, kind, consumer, django_assert_num_queries
):

    settings.REBAC_FIELD_READ_MODE = mode
    model, relation, field = (
        (CodeRef, "coded", "code") if kind == "foreign-object" else (LooseRef, "folder", "folder")
    )
    for matched in (False, True):
        with system_context(reason="move hidden unconstrained key"):
            model.objects.filter(pk=2).update(
                **(
                    {"code": "present" if matched else "missing"}
                    if kind == "foreign-object"
                    else {"folder_id": 1 if matched else 999}
                )
            )
        base = model.objects.with_actor(ACTOR).order_by("pk")
        selected = base.select_related(relation)
        assert selected.count() == 2
        assert selected.filter(pk=2).exists()
        if consumer == "select-related":
            for loader in ("select_related", "rebac_select_related"):
                rows = list(getattr(base, loader)(relation))
                assert [row.pk for row in rows] == [1, 2]
                with django_assert_num_queries(0):
                    assert getattr(rows[0], relation).pk == 1
                    assert (
                        getattr(rows[1], "code" if kind == "foreign-object" else "folder_id")
                        is None
                    )
                    assert getattr(rows[1], relation, None) is None
                    assert field in redacted_fields(rows[1])
                    assert (field in omitted_fields(rows[1])) == (mode == "omit")
        else:
            # Keep an unconstrained INNER join live after its alias is masked.
            aliased = base.alias(unused=F(f"{relation}__parent"))
            with pytest.raises(PermissionDenied):
                consume_review_rows(aliased, consumer)


@pytest.mark.contract("ENF.unconstrained-to-one", "ENF.refresh-keeps-redaction")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
def test_foreign_object_hidden_cache_and_refresh(
    unconstrained_world, settings, mode, django_assert_num_queries
):

    settings.REBAC_FIELD_READ_MODE = mode
    with system_context(reason="match the hidden virtual key"):
        CodeRef.objects.filter(pk=2).update(code="present")
    root = CodeRef.objects.with_actor(ACTOR).select_related("coded").get(pk=2)
    with django_assert_num_queries(0):
        assert root.code is None
        assert getattr(root, "coded", None) is None
        assert root._state.fields_cache.get("coded") is None
    root.refresh_from_db(from_queryset=CodeRef._base_manager.select_related("coded"))
    with django_assert_num_queries(0):
        assert root.code is None
        assert getattr(root, "coded", None) is None
        assert root._state.fields_cache.get("coded") is None


@pytest.mark.contract("ENF.unconstrained-to-one", "SURF.evaluation-forms")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise", "allow"])
@pytest.mark.parametrize("consumer", ["list", "iterator", "aiterator"])
def test_relation_review_selection_keeps_shared_join(unconstrained_world, settings, mode, consumer):
    settings.REBAC_FIELD_READ_MODE = mode
    install_schema(unconstrained_world.replace("permission read__folder = reader", ""))
    rows = (
        LooseRef.objects.with_actor(ACTOR)
        .annotate(p=Coalesce("folder__parent_id", Value(0)))
        .filter(p=0)
        .order_by("pk")
    )
    assert rows.count() == 1
    assert [row.pk for row in consume_review_rows(rows, consumer)] == [1]
    selected = rows.select_related("folder")
    assert selected.count() == 1
    assert [row.pk for row in consume_review_rows(selected, consumer)] == [1]
    assert len(selected) == selected.count() == 1
    assert [row.pk for row in selected.sudo(reason="shared join control")] == [1]


@pytest.mark.contract("ENF.unconstrained-to-one", "SURF.evaluation-forms")
@pytest.mark.parametrize("mode", ["redact", "omit", "raise", "allow"])
@pytest.mark.parametrize("kind", ["foreign-object", "foreign-key"])
def test_relation_review_selection_membership_and_clones(unconstrained_world, settings, mode, kind):
    settings.REBAC_FIELD_READ_MODE = mode
    model, relation = (CodeRef, "coded") if kind == "foreign-object" else (LooseRef, "folder")
    original = model.objects.with_actor(ACTOR).select_related(relation).order_by("pk")
    variants = [
        original,
        model.objects.sudo(reason="fresh bypass").select_related(relation).order_by("pk"),
        model.objects.with_actor(ACTOR)
        .on_field_deny("allow")
        .select_related(relation)
        .order_by("pk"),
    ]
    for rows in variants:
        assert rows.count() == 2
        assert [row.pk for row in rows] == [1, 2]
    for clone in (
        original.sudo(reason="clone after evaluation"),
        original.on_field_deny("allow"),
        original.system_context(reason="system clone"),
        original.all(),
    ):
        assert clone.count() == 2
        assert [row.pk for row in clone] == [1, 2]
    with system_context(reason="ambient fresh selection"):
        fresh = model.objects.select_related(relation).order_by("pk")
        assert fresh.count() == len(fresh) == 2


ADMISSION_SCHEMA = """
definition auth/user {}
definition spec/folder {
    relation reader: auth/user
    permission read = reader
    permission write = nil
}
definition spec/doc { permission read = authenticated }
"""
LIVE_ADMISSION_SCHEMA = ADMISSION_SCHEMA.replace(
    "permission read = reader",
    "relation parent: spec/folder // rebac:field=parent\n"
    "permission read = (reader + parent->reader)",
)
EXPIRING_ADMISSION_SCHEMA = "use expiration\n" + ADMISSION_SCHEMA.replace(
    "relation reader: auth/user", "relation reader: auth/user with expiration"
)


@pytest.fixture
def admission_world(settings, request):
    # Count compiled admission batches, independently of the optional walk's
    # small point probes. Other run-level mechanisms remain configured.
    settings.REBAC_BOUNDED_WALK = False
    kind = getattr(request, "param", "eligible")
    schema = {
        "eligible": ADMISSION_SCHEMA,
        "live": LIVE_ADMISSION_SCHEMA,
        "expiration": EXPIRING_ADMISSION_SCHEMA,
        "caveat": "caveat allowed(flag bool) { flag }\n" + ADMISSION_SCHEMA,
    }[kind]
    with security_world(schema):
        with system_context(reason="sibling admission fixture"):
            Folder.objects.bulk_create([Folder(pk=20), Folder(pk=21)])
            Folder.objects.bulk_create([Folder(pk=pk, parent_id=20) for pk in (10, 11, 12)])
            Doc.objects.create(pk=1)
            Doc.objects.bulk_create(
                [
                    Doc(pk=pk, parent_id=1, folder_id=folder, label="hidden", object_id=pk)
                    for pk, folder in ((2, 10), (3, 10), (4, 11), (5, 12))
                ]
            )
            Doc.objects.create(pk=6, parent_id=2, folder_id=10, label="nested")
        grants = [
            RelationshipTuple(ObjectRef("spec/folder", str(pk)), "reader", ACTOR)
            for pk in ((20,) if kind == "live" else (10, 11, 12, 20))
        ]
        write_relationships(grants)
        # Scope is explicit in each test, including under SPEC_SCOPE=request.
        yield grants[0]


def admission_children(ids=(2, 3, 4), *, actor=ACTOR, path="folder"):
    rows = Doc.objects.filter(pk__in=ids).order_by("pk").rebac_select_related(path)
    return rows.with_actor(actor) if actor is not None else rows


def admission_page(*children, actor=ACTOR):
    rows = Doc.objects.filter(pk=1).prefetch_related(
        *(
            Prefetch("doc_set", queryset=rows, to_attr=f"sibling_{i}")
            for i, rows in enumerate(children)
        )
    )
    return rows.with_actor(actor) if actor is not None else rows


def admission_shape(shape):
    if shape == "nested":
        nested = admission_children((2,)).prefetch_related(
            Prefetch("doc_set", queryset=admission_children((6,)), to_attr="nested")
        )
        return admission_page(nested, admission_children((3,)))
    if shape == "overlap":
        return admission_page(
            admission_children((2, 4)), admission_children((4, 5)), admission_children((2, 5))
        )
    return admission_page(*(admission_children() for _ in range(2 if shape == "two" else 3)))


def assert_admission_delivery(root, shape):
    lists = [root.sibling_0, root.sibling_1]
    if shape == "nested":
        lists.append(root.sibling_0[0].nested)
        wanted = [[10], [10], [10]]
    elif shape == "overlap":
        lists.append(root.sibling_2)
        wanted = [[10, 11], [11, 12], [10, 12]]
    else:
        if shape == "three":
            lists.append(root.sibling_2)
        wanted = [[10, 10, 11]] * len(lists)
    assert [[row.folder.pk for row in rows] for rows in lists] == wanted
    copies = [row.folder for rows in lists for row in rows]
    assert len({id(row) for row in copies}) == len(copies)
    assert all(row.actor() == row.folder.actor() == ACTOR for rows in lists for row in rows)


@contextmanager
def assert_admission_batches(
    candidates, record_property, *, resource_type="spec/folder", action="read"
):
    # Public held_many can lower its candidates. Joined rows and field gates
    # must dispatch a compiled projection for each group of undecided ids.
    gate = (resource_type, action, "other", "compiled:origin")
    batches = []
    statements = 0

    def capture(execute, sql, params, many, context):
        nonlocal statements
        statements += 1
        # count_scopes is the outer wrapper. It has already counted this dispatch.
        dispatched = counts.dispatched.get(gate, 0)
        if dispatched > len(batches):
            assert dispatched == len(batches) + 1
            batches.append(params)
        return execute(sql, params, many, context)

    with count_scopes() as counts, connection.execute_wrapper(capture):
        yield

    gates = {key: n for key, n in counts.dispatched.items() if key[2] != "root"}
    assert gates == {gate: len(candidates)}
    events = map(json.loads, counts.json_lines().splitlines())
    projections = (event for event in events if event.get("origin") == "other")
    observed = Counter()
    for params, event in zip(batches, projections, strict=True):
        # After the scope (including its padded slots) come the two CASE
        # results and the outer, unpadded identity list.
        yes, no, *ids = params[event["size"]["placed"]["binds"] :]
        assert (yes, no) == (True, False)
        observed[tuple(sorted(map(str, ids)))] += 1
    record_property("spec.admission_candidates", repr(candidates))
    record_property("spec.admission_batches", observed.total())
    record_property("spec.prefetch_statements", statements)
    assert observed == Counter(tuple(sorted(keys)) for keys in candidates)


@pytest.mark.contract(
    "ENF.select-related-guard", "ENF.prefetch-related-scoped", "CONS.read-snapshot"
)
@pytest.mark.parametrize("shape", ["two", "three", "overlap", "nested"])
@pytest.mark.parametrize("consumer", ["list", "iterator", "optimizer_fetch"])
@pytest.mark.parametrize("snapshot", [False, True])
def test_sibling_admission_reuses_eligible_decisions(
    admission_world, shape, consumer, snapshot, record_property
):
    list(admission_shape(shape))  # warm policy state outside the measured evaluator
    candidates = [("10",)] if shape == "nested" else [("10", "11")]
    if shape == "overlap":
        candidates.append(("12",))
    with evaluator_scope(), read_snapshot() if snapshot else nullcontext():
        with assert_admission_batches(candidates, record_property):
            rows = admission_shape(shape)
            if consumer == "iterator":
                (root,) = rows.iterator(chunk_size=1)
            elif consumer == "optimizer_fetch":
                (root,) = django_fetch(rows)
            else:
                (root,) = rows
        assert_admission_delivery(root, shape)


@pytest.mark.contract("ENF.select-related-guard", "CONS.evaluator-ineligible")
@pytest.mark.parametrize("shape", ["two", "three", "overlap", "nested"])
@pytest.mark.parametrize(
    ("admission_world", "reason"),
    [
        ("eligible", "atomic"),
        ("eligible", "manual_transaction"),
        ("live", "live"),
        ("expiration", "expiration"),
        ("caveat", "caveat"),
        ("eligible", "no_scope"),
    ],
    indirect=["admission_world"],
)
def test_sibling_admission_ineligible_decides_each_guard(
    admission_world, shape, reason, record_property
):
    list(admission_shape(shape))
    candidates = {
        "two": [("10", "11")] * 2,
        "three": [("10", "11")] * 3,
        "nested": [("10",)] * 3,
        "overlap": [("10", "11"), ("11", "12"), ("10", "12")],
    }[shape]
    try:
        if reason == "manual_transaction":
            transaction.set_autocommit(False)
        with evaluator_scope() if reason != "no_scope" else nullcontext():
            with transaction.atomic() if reason == "atomic" else nullcontext():
                with assert_admission_batches(candidates, record_property):
                    (root,) = admission_shape(shape)
                assert_admission_delivery(root, shape)
    finally:
        if reason == "manual_transaction":
            transaction.rollback()
            transaction.set_autocommit(True)


@pytest.mark.contract("ENF.select-related-guard", "ENF.display-fields-delivery")
def test_sibling_admission_reuses_denied_ids(admission_world, settings, record_property):
    settings.REBAC_DISPLAY_FIELDS = "fallback"
    display.declare(Folder, "id")
    backend().delete_relationship(
        RelationshipTuple(ObjectRef("spec/folder", "12"), "reader", ACTOR)
    )
    try:
        with evaluator_scope(), assert_admission_batches([("10", "11"), ("12",)], record_property):
            (root,) = admission_shape("overlap")
        for index, wanted in enumerate(([10, 11], [11, 12], [10, 12])):
            children = getattr(root, f"sibling_{index}")
            assert [row.folder.pk for row in children] == wanted
            for row in children:
                assert row.folder.actor() == ACTOR
                assert display.is_display_row(row.folder) == (row.folder.pk == 12)
                assert row.folder.parent_id == (None if row.folder.pk == 12 else 20)
    finally:
        display.declare(Folder)


@pytest.mark.contract("ENF.select-related-guard", "CONS.evaluator-invalidate")
@pytest.mark.parametrize("boundary", ["invalidate", "fresh_scope"])
def test_sibling_admission_reuses_later_evaluations(admission_world, boundary, record_property):
    list(admission_shape("two"))
    with assert_admission_batches([("10", "11")] * 2, record_property):
        with evaluator_scope() as evaluator:
            for _ in range(2):
                (root,) = admission_shape("two")
                assert_admission_delivery(root, "two")
            if boundary == "invalidate":
                evaluator.invalidate()
                assert evaluator.stats()["visibility_ids"] == 0
            with evaluator_scope() if boundary == "fresh_scope" else nullcontext():
                (root,) = admission_shape("two")
                assert_admission_delivery(root, "two")


@pytest.mark.contract("ENF.select-related-guard", "CONS.evaluator-bound")
@pytest.mark.parametrize("budget", [1, 2])
def test_sibling_admission_bounds_per_id_decisions(
    admission_world, settings, budget, record_property
):
    settings.REBAC_EVALUATOR_CACHE_SIZE = budget
    candidates = [("10", "11"), ("12",) if budget == 2 else ("11", "12"), ("10",)]
    with evaluator_scope() as evaluator, assert_admission_batches(candidates, record_property):
        (root,) = admission_page(
            admission_children((2, 4)), admission_children((4, 5)), admission_children((2,))
        )
        assert root.sibling_2[0].folder.pk == 10
        stats = evaluator.stats()
        assert stats["visibility_entries"] == stats["visibility_ids"] <= budget


@pytest.mark.contract("ENF.select-related-guard", "ENF.prefetch-related-scoped")
def test_sibling_admission_reuses_held_row_completion(admission_world, record_property):
    list(admission_shape("two"))
    with evaluator_scope(), assert_admission_batches([("10", "11")], record_property):
        (root,) = (
            Doc.objects.with_actor(ACTOR)
            .filter(pk=1)
            .prefetch_related(Prefetch("doc_set", queryset=admission_children()))
        )
        # Django gives the related manager a queryset holding prefetched rows;
        # its completion still stamps and guards them, under the same evaluator.
        children = list(root.doc_set.all())
        assert [row.folder.pk for row in children] == [10, 10, 11]
        assert all(row.actor() == row.folder.actor() == ACTOR for row in children)


@pytest.mark.contract("ENF.field-omit", "ENF.field-all-rows-not-refused", "CONS.evaluator-bound")
def test_field_visibility_reuses_per_id_equal_actions(admission_world, settings, record_property):
    settings.REBAC_FIELD_READ_MODE = "redact"
    install_schema(
        ADMISSION_SCHEMA.replace(
            "permission read = authenticated",
            "relation field_reader: auth/user\npermission read = authenticated\n"
            "permission read__label = field_reader\npermission read__object_id = field_reader",
        )
    )
    write_relationships([RelationshipTuple(ObjectRef("spec/doc", "2"), "field_reader", ACTOR)])
    # The two equal actions share the first action's projection.
    with (
        evaluator_scope(),
        assert_admission_batches(
            [("2",), ("3",)], record_property, resource_type="spec/doc", action="read__label"
        ),
    ):
        copies = [
            list(Doc.objects.with_actor(ACTOR).filter(pk__in=keys).order_by("pk"))
            for keys in ((2,), (2, 3), (3,))
        ]
    assert [(row.label, row.object_id) for rows in copies for row in rows] == [
        ("hidden", 2),
        ("hidden", 2),
        (None, None),
        (None, None),
    ]


@pytest.mark.contract(
    "ENF.select-related-guard", "ENF.field-omit", "ENF.field-all-rows-not-refused"
)
@pytest.mark.parametrize("mode", ["redact", "omit", "raise"])
@pytest.mark.parametrize("hidden", ["target_field", "association"])
def test_sibling_admission_redacts_every_copy(admission_world, settings, mode, hidden):
    settings.REBAC_FIELD_READ_MODE = mode
    install_schema(
        ADMISSION_SCHEMA.replace(
            "permission write = nil", "permission write = nil\npermission read__parent = nil"
        ).replace(
            "permission read = authenticated",
            "permission read = authenticated\npermission read__label = nil"
            + ("\npermission read__folder = nil" if hidden == "association" else ""),
        )
    )

    def delivered(row):
        assert row.label is None
        assert row.actor() == ACTOR
        fields = {"label", "folder"} if hidden == "association" else {"label"}
        assert redacted_fields(row) == fields
        assert omitted_fields(row) == (fields if mode == "omit" else set())
        if hidden == "association":
            assert row.folder is None and row.folder_id is None
            return row.pk, None
        target = row.folder
        assert target.actor() == ACTOR
        assert target.parent_id is None and target.parent is None
        assert redacted_fields(target) == {"parent"}
        assert omitted_fields(target) == ({"parent"} if mode == "omit" else set())
        return row.pk, target.pk

    control = [delivered(row) for row in admission_children(path="folder__parent")]
    with evaluator_scope():
        (root,) = admission_page(*(admission_children(path="folder__parent") for _ in range(3)))
        for index in range(3):
            assert [delivered(row) for row in getattr(root, f"sibling_{index}")] == control


@pytest.mark.contract("ENF.select-related-guard", "CONS.evaluator-library-write-invalidates")
@pytest.mark.parametrize(
    ("admission_world", "change"),
    [
        ("eligible", "revoke"),
        ("live", "revoke"),
        ("live", "move"),
        ("eligible", "other_connection"),
        ("live", "other_connection"),
        ("eligible", "independent_root"),
        ("live", "independent_root"),
    ],
    indirect=["admission_world"],
)
def test_sibling_admission_observes_change_before_later_guard(
    admission_world, change, record_property
):
    changed = False
    inner_denied = False

    def revoke():
        try:
            backend().delete_relationship(admission_world)
        finally:
            close_worker_connections(connections.all(initialized_only=True))

    def mutate(sender, instance, **kwargs):
        nonlocal changed, inner_denied
        if instance.pk != 3 or changed:
            return
        changed = True
        if change == "move":
            with system_context(reason="move admitted target"):
                Folder.objects.filter(pk=10).update(parent_id=21)
        elif change == "other_connection":
            with ThreadPoolExecutor(max_workers=1) as executor:
                executor.submit(revoke).result(timeout=30)
        else:
            backend().delete_relationship(admission_world)
        if change == "independent_root":
            with pytest.raises(PermissionDenied, match="select_related"):
                list(admission_children((2,)))
            inner_denied = True

    post_init.connect(mutate, sender=Doc)
    try:
        with evaluator_scope(), pytest.raises(PermissionDenied, match="select_related"):
            list(admission_page(admission_children((2,)), admission_children((3,))))
        assert changed
        assert inner_denied == (change == "independent_root")
        record_property("spec.admission_probe", f"{change}: denied")
    finally:
        post_init.disconnect(mutate, sender=Doc)


@pytest.mark.contract(
    "ENF.select-related-guard", "CONS.read-own-write-in-transaction", "CONS.read-snapshot"
)
@pytest.mark.parametrize("admission_world", ["eligible", "live"], indirect=True)
@pytest.mark.parametrize("snapshot", [False, True])
def test_sibling_admission_forgets_rolled_back_savepoint(
    admission_world, snapshot, record_property
):
    backend().delete_relationship(admission_world)
    savepoints = []
    rolled_back = False

    def mutate(sender, instance, **kwargs):
        nonlocal rolled_back
        if instance.pk == 2 and not savepoints:
            savepoints.append(transaction.savepoint_create())
            write_relationships([admission_world])
        elif instance.pk == 3 and not rolled_back:
            transaction.savepoint_rollback(savepoints[0])
            rolled_back = True

    post_init.connect(mutate, sender=Doc)
    try:
        with evaluator_scope(), read_snapshot() if snapshot else transaction.atomic():
            with pytest.raises(PermissionDenied, match="select_related"):
                list(admission_page(admission_children((2,)), admission_children((3,))))
            assert rolled_back
            assert (
                backend().held(
                    subject=ACTOR, action="read", resource_type="spec/folder", ids=["10"]
                )
                == set()
            )
        record_property("spec.admission_probe", "rolled-back savepoint: denied")
    finally:
        post_init.disconnect(mutate, sender=Doc)


@pytest.mark.contract("ENF.select-related-guard", "CONS.expiry-at-execution")
@pytest.mark.parametrize("admission_world", ["expiration"], indirect=True)
def test_sibling_admission_observes_expiry_between_guards(admission_world, record_property):
    list(admission_shape("two"))
    backend().delete_relationship(admission_world)
    deadline = timezone.now() + timedelta(seconds=1.5)
    write_relationships(
        [RelationshipTuple(ObjectRef("spec/folder", "10"), "reader", ACTOR, expires_at=deadline)]
    )
    waited = False

    def expire(sender, instance, **kwargs):
        nonlocal waited
        if instance.pk == 3 and not waited:
            waited = True
            time.sleep(max(0, (deadline - timezone.now()).total_seconds()) + 0.3)

    post_init.connect(expire, sender=Doc)
    try:
        with evaluator_scope(), pytest.raises(PermissionDenied, match="select_related"):
            list(admission_page(admission_children((2,)), admission_children((3,))))
        assert waited  # the first guard succeeded before the deadline
        record_property("spec.admission_probe", "expired grant: denied")
    finally:
        post_init.disconnect(expire, sender=Doc)


@pytest.mark.contract("ENF.select-related-guard", "ENF.caller-prefetch-own-scope")
@pytest.mark.parametrize("dimension", ["actor", "action"])
def test_sibling_admission_distinguishes_authority(admission_world, monkeypatch, dimension):
    def change_action(sender, instance, **kwargs):
        if instance.pk == 3:
            monkeypatch.setattr(Folder._meta, "rebac_default_action", "write", raising=False)

    if dimension == "action":
        post_init.connect(change_action, sender=Doc)
    try:
        other = SubjectRef.of("auth/user", "2") if dimension == "actor" else ACTOR
        with evaluator_scope(), pytest.raises(PermissionDenied, match="select_related"):
            list(admission_page(admission_children((2,)), admission_children((3,), actor=other)))
    finally:
        post_init.disconnect(change_action, sender=Doc)


@pytest.mark.contract("ENF.select-related-guard", "ENF.sudo-pin-no-propagation")
@pytest.mark.parametrize("bypass", ["sudo", "system_context"])
def test_sibling_admission_bypass_keeps_relation_scope(admission_world, bypass):
    with evaluator_scope():
        list(admission_children((2,)))
        backend().delete_relationship(admission_world)
        rows = getattr(admission_children((3,), actor=None), bypass)(reason="guarded bypass")
        with actor_context(ACTOR), pytest.raises(PermissionDenied, match="select_related"):
            list(rows)
    # An ambient bypass with no pin covers the relation, and keeps no admission.
    with evaluator_scope() as evaluator, system_context(reason="ambient related bypass"):
        (root,) = admission_page(
            *(admission_children((2,), actor=None) for _ in range(2)), actor=None
        )
        assert root.sibling_0[0].folder.pk == root.sibling_1[0].folder.pk == 10
        assert evaluator.stats()["visibility_entries"] == 0


@pytest.mark.contract("ENF.select-related-guard", "SURF.evaluation-forms")
@pytest.mark.parametrize("consumer", ["async_for", "aget", "aiterator"])
def test_sibling_admission_async_evaluator_scopes(admission_world, consumer):
    async def read(actor):
        with evaluator_scope(), actor_context(actor):
            rows = admission_page(
                *(admission_children((2,), actor=None) for _ in range(2)), actor=None
            )
            try:
                if consumer == "aget":
                    root = await rows.aget()
                elif consumer == "aiterator":
                    (root,) = [row async for row in rows.aiterator(chunk_size=1)]
                else:
                    (root,) = [row async for row in rows]
            except PermissionDenied:
                return False
            assert root.sibling_0[0].folder.actor() == root.sibling_1[0].folder.actor() == actor
            return True

    async def concurrent():
        return await asyncio.gather(read(ACTOR), read(ACTOR), read(SubjectRef.of("auth/user", "2")))

    assert async_to_sync(concurrent)() == [True, True, False]
    backend().delete_relationship(admission_world)
    assert async_to_sync(read)(ACTOR) is False


@pytest.mark.contract("ENF.select-related-guard", "SURF.evaluation-forms")
@pytest.mark.parametrize("consumer", ["iterator", "aiterator"])
@pytest.mark.parametrize("stop", ["guard", "close", "close-tuples"])
def test_iterator_closes_cursor_on_early_exit(admission_world, monkeypatch, consumer, stop):
    backend().delete_relationship(admission_world)
    # The first folder is readable. The second chunk must refuse its folder.
    rows = admission_children((2, 4)).order_by("-pk")
    if stop == "close-tuples":
        rows = rows.values_list("pk")

    # Observe only this read, without keeping Django's generators alive.
    streams = weakref.WeakSet()
    threads = []
    cursor_iter = compiler.cursor_iter

    def observe(*args, **kwargs):
        stream = cursor_iter(*args, **kwargs)
        streams.add(stream)
        owner = get_ident()
        try:
            yield from stream
        finally:
            threads.append((owner, get_ident()))

    monkeypatch.setattr(compiler, "cursor_iter", observe)

    async def read():
        chunks = rows.aiterator(chunk_size=1)
        async for first in chunks:
            assert (first if stop == "close-tuples" else (first.pk,)) == (4,)
            break
        assert any(stream.gi_suspended for stream in streams)
        if stop == "guard":
            with pytest.raises(PermissionDenied) as refused:
                await anext(chunks)
            assert "select_related" in str(refused.value)
        else:
            await chunks.aclose()
        assert not any(stream.gi_suspended for stream in streams)

    was_enabled = gc.isenabled()
    gc.disable()
    try:
        if consumer == "aiterator":
            async_to_sync(read)()
        else:
            chunks = rows.iterator(chunk_size=1)
            first = next(chunks)
            assert (first if stop == "close-tuples" else (first.pk,)) == (4,)
            assert any(stream.gi_suspended for stream in streams)
            if stop == "guard":
                # A caller retaining the exception also retains its traceback.
                with pytest.raises(PermissionDenied) as refused:
                    next(chunks)
                assert "select_related" in str(refused.value)
            else:
                chunks.close()
            assert not any(stream.gi_suspended for stream in streams)
        assert threads and all(owner == closer for owner, closer in threads)
    finally:
        if was_enabled:
            gc.enable()


@pytest.mark.contract("ENF.select-related-guard", "CONS.scope-policy-snapshot")
@pytest.mark.parametrize("publication", ["same_backend", "new_backend", "stored"])
def test_sibling_admission_observes_policy_change(
    admission_world, tmp_path, monkeypatch, publication
):
    if publication == "stored":
        source = tmp_path / "permissions.zed"
        source.write_text(ADMISSION_SCHEMA)
        monkeypatch.setattr(
            apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False
        )
        call_command("rebac", "sync", stdout=StringIO(), stderr=StringIO())
        reset_backend()
    changed = False

    def publish(sender, instance, **kwargs):
        nonlocal changed
        if instance.pk != 3 or changed:
            return
        changed = True
        if publication == "stored":
            permission = SchemaPermission.objects.get(
                definition__resource_type="spec/folder", name="read"
            )
            permission.expression = "nil"
            permission.save(update_fields=["expression"])
        else:
            install_schema(
                ADMISSION_SCHEMA.replace("permission read = reader", "permission read = nil"),
                backend=backend() if publication == "same_backend" else None,
            )

    post_init.connect(publish, sender=Doc)
    try:
        with evaluator_scope(), pytest.raises(PermissionDenied, match="select_related"):
            list(admission_page(admission_children((2,)), admission_children((3,))))
        assert changed
    finally:
        post_init.disconnect(publish, sender=Doc)


@pytest.mark.contract("ENF.select-related-guard", "ROUTE.post-fetch-on-read-alias")
@pytest.mark.second_database
@pytest.mark.django_db(transaction=True, databases=["default", "second"])
def test_sibling_admission_distinguishes_databases(admission_world):
    with security_world(ADMISSION_SCHEMA, using="second"):
        with system_context(reason="second admission store"):
            Folder.objects.using("second").create(pk=10)
            Doc.objects.using("second").create(pk=1)
            Doc.objects.using("second").create(pk=2, parent_id=1, folder_id=10)
        first = admission_children((2,)).using("default")
        second = admission_children((2,)).using("second").select_related("parent")
        with evaluator_scope(), pytest.raises(PermissionDenied, match="select_related"):
            list(admission_page(first, second).using("default"))
