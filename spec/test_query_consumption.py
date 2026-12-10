"""A SQL consumer must not bypass a queryset's lazy actor scope."""

import gc
import weakref
from contextlib import nullcontext
from io import StringIO

import pytest
from asgiref.sync import async_to_sync
from django.apps import apps
from django.core.management import call_command
from django.db import connection, transaction
from django.db.migrations.state import ProjectState
from django.db.models import Count, Exists, OuterRef, Prefetch, Subquery, Value
from django.db.models.sql.constants import LOUTER
from django.test.utils import CaptureQueriesContext
from django_cte import CTE, with_cte
from django_cte.jitmixin import JITMixin, jit_mixin

from rebac import (
    MissingActorError,
    ObjectRef,
    PermissionDenied,
    RelationshipTuple,
    SubjectRef,
    actor_context,
    backend,
    evaluator_scope,
    share_id_sets,
    write_relationships,
)
from rebac.backends import reset_backend
from rebac.field_visibility import omitted_fields, redacted_fields
from rebac.models import SchemaDefinition, SchemaPermission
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


@pytest.mark.contract("CONS.scope-policy-snapshot", "SURF.embedded-same-rows")
@pytest.mark.parametrize("scope", ["none", "request", "transaction"])
def test_evaluation_includes_nested_compilation(stored_query_world, settings, scope):
    settings.REBAC_FIELD_READ_MODE = "redact"
    backend().schema()  # setting_changed invalidates the fixture's warm policy.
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
    # Observe the public compiled-scope seam even in the all-mechanisms run.
    settings.REBAC_ROW_SCOPE = False
    local = backend()
    local.schema()
    scopes = []
    prepare = local.queryset_filter

    def counted_scope(*args, **kwargs):
        scopes.append((kwargs["model"], kwargs["action"]))
        return prepare(*args, **kwargs)

    monkeypatch.setattr(local, "queryset_filter", counted_scope)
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


def condition_join(rows, lookup, *, outer):
    # The CTE body reads nothing protected; only the join condition does.
    cte = CTE(Doc._base_manager.values("pk"), name="condition_join_docs")
    join_type = {"_join_type": LOUTER} if outer else {}
    return with_cte(cte, select=cte.join(rows, pk=cte.col.pk, **lookup, **join_type))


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
