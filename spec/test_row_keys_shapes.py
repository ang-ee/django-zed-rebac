"""Stored membership, proposal 0030. The two legacy Django projects run in isolation."""

import json
import os
import sqlite3
import subprocess
import sys
from collections import Counter, deque
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from hashlib import sha256
from itertools import product
from pathlib import Path
from unittest.mock import patch

import pytest
from django.db import connection, connections
from django.db.models import Exists, F, OuterRef, Q, Value
from django.test import override_settings

from spec import settings as spec_settings

pytestmark = pytest.mark.contract("KEYS.equal-rows")


def _capture(project, layout, *partition):
    """Replay the tiny benchmark or retained plan shapes in a fresh SQLite process."""
    import django

    os.environ["DJANGO_SETTINGS_MODULE"] = (
        "tests.settings_bench"
        if project in ("bench", "choices", "census", "every_link", "profiles")
        else "tests.settings"
    )
    os.environ["REBAC_BENCH_STORAGE"] = layout
    os.environ.pop("REBAC_TEST_POSTGRES_URL", None)
    os.environ.pop("REBAC_BENCH_POLICY", None)
    if project == "every_link":
        os.environ["REBAC_BENCH_POLICY"] = project
    django.setup()
    from django.core.management import call_command

    from rebac.compile import ctes, read
    from tests.scope_scale_limits import query_fingerprints

    assert connection.vendor == "sqlite" and connection.settings_dict["NAME"] == ":memory:"
    for app in ("contenttypes", "auth", "rebac"):
        call_command("migrate", app, verbosity=0)
    call_command("migrate", run_syncdb=True, verbosity=0)
    results = {}
    templates = []
    kept = read._Operation._kept

    def lookup(operation, full, limits=None):
        # Observe the actual compiled lookup, including the full profile.
        # Lowered lookups and remembered size decisions have a different prefix.
        if project == "columns" or full[len(operation.shape)] == "scope":
            templates.append((full, operation.actor))
        return kept(operation, full, limits)

    @contextmanager
    def record(group):
        # Hash the raw statement and ordered parameters at dispatch, before
        # driver adaptation. Keep each pair and each repetition in order.
        digest = sha256()
        count = 0
        dispatched = []
        templates.clear()

        def capture(execute, sql, params, many, context):
            nonlocal count
            if sql.lstrip("(").startswith(("SELECT", "WITH")):
                pair = query_fingerprints(sql, params or ())
                if project == "columns":
                    dispatched.append(pair)
                if group in ("False", "keys"):
                    dispatched.append((pair["sql_sha256"], pair["params_sha256"], tuple(templates)))
                    templates.clear()
                digest.update(bytes.fromhex(pair["sql_sha256"]))
                digest.update(bytes.fromhex(pair["params_sha256"]))
                count += 1
            return execute(sql, params, many, context)

        with connection.execute_wrapper(capture):
            yield dispatched
        assert count and group not in results
        if project == "columns":
            results[group] = {
                "sql": [pair["sql_sha256"] for pair in dispatched],
                "params": [pair["params_sha256"] for pair in dispatched],
                "keys": ctes.signature("", tuple(templates)).hex(),
            }
        else:
            results[group] = [count, digest.hexdigest()]

    # Fix inputs, never rewrite the SQL or strip a bind from the result.
    with (
        override_settings(DEBUG=False, REBAC_LOCAL_BACKEND_STORAGE=layout),
        patch("django.utils.timezone.now", return_value=datetime(2026, 1, 1, tzinfo=UTC)),
        patch.object(read._Operation, "_kept", lookup)
        if project in ("bench", "census", "every_link", "columns")
        else nullcontext(),
    ):
        if project == "bench":
            results["w4"] = _benchmark(record)
        elif project == "profiles":
            return _profiles()
        elif project in ("census", "every_link"):
            return _paired_census(templates, *map(int, partition))
        elif project == "columns":
            from rebac import (
                CheckItem,
                ObjectRef,
                RelationshipTuple,
                SubjectRef,
                permission_expression,
                resolve_subjects,
                system_context,
            )
            from rebac.testing import install_schema
            from tests.testapp.models import Attachment, Shelf, TreeNode

            local = install_schema("""
                definition auth/user {}
                definition tree/node {
                    relation viewer: auth/user
                    relation lineage: tree/node // rebac:lineage={"path":"path","parent":"parent","scope":["space","zone"],"width":6}
                    permission read = lineage->viewer
                }
                definition test/shelf {
                    relation viewer: auth/user
                    permission read = viewer
                }
                definition test/attachment {
                    relation target: tree/node | test/shelf // rebac:field={"path":"target","generic":true}
                    relation viewer: auth/user
                    permission read = (target->read + viewer)
                    permission inspect = target->read
                }
            """)
            actor = SubjectRef.of("auth/user", "1")
            with system_context(reason="one inherited, one direct and one denied attachment"):
                root = TreeNode.objects.create(pk=1, path="/000001/")
                child = TreeNode.objects.create(pk=2, parent=root, path="/000001/000002/")
                shelf = Shelf.objects.create(pk=1)
                for pk, target in enumerate((child, shelf, shelf), 1):
                    Attachment.objects.create(pk=pk, target=target)
            kind = "test/attachment"
            local.write_relationships(
                [
                    RelationshipTuple(ObjectRef("tree/node", "1"), "viewer", actor),
                    RelationshipTuple(ObjectRef(kind, "2"), "viewer", actor),
                ]
            )
            ids = ("3", "1", "2")
            candidates = dict(subject=actor, resource_type=kind, ids=ids)
            for mode in (False, "keys"):
                with override_settings(REBAC_ROW_SCOPE=mode, REBAC_BOUNDED_WALK=False):
                    rows = Attachment._base_manager.filter(pk__in=[3, 1, 2]).order_by("pk")
                    column = permission_expression(Attachment, "read", actor=actor)
                    query = rows.values_list("pk", column)
                    with record(f"{mode}-column"):
                        assert list(query) == [(1, True), (2, True), (3, False)]
                        assert templates
                    # The restricted EXISTS shape is PostgreSQL's. Render only,
                    # on the same in-memory SQLite fixture as the census.
                    with compiler_for("postgresql"):
                        templates.clear()
                        sql, params = query.query.clone().get_compiler(using="default").as_sql()
                        assert "CASE WHEN EXISTS (WITH RECURSIVE" in sql and templates
                        results[f"{mode}-exists"] = {
                            **query_fingerprints(sql, params),
                            "keys": ctes.signature("", tuple(templates)).hex(),
                        }
                    with record(f"{mode}-held"):
                        assert local.held(action="read", **candidates) == {"1", "2"}
                    with record(f"{mode}-actions"):
                        assert local.held_many(
                            actions=frozenset({"read", "viewer", "inspect"}), **candidates
                        ) == {"read": {"1", "2"}, "viewer": {"2"}, "inspect": {"1"}}
                    with record(f"{mode}-bulk"):
                        checks = [CheckItem(actor, "read", ObjectRef(kind, pk)) for pk in ids]
                        assert [r.allowed for r in local.check_bulk_permissions(checks)] == [
                            False,
                            True,
                            True,
                        ]
            with override_settings(REBAC_BOUNDED_WALK="decide"), record("walk"):
                assert local.held(action="viewer", **candidates) == {"2"}
            with record("subjects"):
                assert len(resolve_subjects(SubjectRef.of(kind, pk) for pk in ids)) == 3
        elif project == "parent-links":
            _parent_links()
        elif project == "choices":
            _selection_paths()
        else:
            _plans(record)
    return results


def _parent_links():
    """The testapp has both a foreign key to a child and a child's own parent link."""
    from django.contrib.auth import get_user_model

    from rebac import (
        ObjectRef,
        RelationshipTuple,
        SubjectRef,
        evaluator_scope,
        rowscope,
        system_context,
    )
    from rebac._id import integer_primary_key
    from rebac.testing import count_scopes, install_schema
    from tests.testapp.models import (
        NativeParentLinkedBranch,
        NativeParentLinkedChild,
        NativeParentLinkedRecord,
        ParentLinkedChild,
        TextIdentityPrimaryPost,
    )

    link = NativeParentLinkedChild._meta.pk
    assert integer_primary_key(NativeParentLinkedChild, "pk") is link
    assert integer_primary_key(ParentLinkedChild, "pk") is None  # encoded integer
    with patch.object(link, "foreign_related_fields", (TextIdentityPrimaryPost._meta.pk,)):
        assert integer_primary_key(NativeParentLinkedChild, "pk") is None

    local = install_schema("""
        definition auth/user {}
        definition test/nativeparentlinkedresource {
            relation viewer: auth/user
            permission read = viewer
        }
        definition test/nativeparentlinkedbranch {
            relation base: test/nativeparentlinkedresource // rebac:field=nativeparentlinkedresource_ptr
            permission read = base->read
        }
        definition test/nativeparentlinkedchild {
            relation viewer: auth/user
            permission read = viewer
        }
        definition test/nativeparentlinkedrecord {
            relation child: test/nativeparentlinkedchild // rebac:field=child
            permission read = child->read
            permission own = child
        }
    """)
    with system_context(reason="distinct source and target ids"):
        owner = get_user_model().objects.create(username="reader")
        for pk in (1, 2):
            NativeParentLinkedChild.objects.create(id=pk, owner=owner)
            NativeParentLinkedRecord.objects.create(pk=pk + 10, child_id=pk)
            NativeParentLinkedBranch.objects.create(id=pk + 20)
    user = SubjectRef.of("auth/user", str(owner.pk))
    child = SubjectRef.of("test/nativeparentlinkedchild", "2")
    local.write_relationships(
        [
            RelationshipTuple(ObjectRef("test/nativeparentlinkedchild", "1"), "viewer", user),
            RelationshipTuple(ObjectRef("test/nativeparentlinkedresource", "22"), "viewer", user),
        ]
    )

    def check(model, action, actor, ids, expected):
        kind = model._meta.rebac_resource_type
        question = dict(subject=actor, action=action, resource_type=kind, ids=ids)

        def select():
            rows = model.objects.with_actor(actor).with_action(action).order_by("pk")
            return (
                list(rows.values_list("pk", flat=True)),
                local.held(**question),
                list(rows.scoped().values_list("pk", flat=True)),
            )

        with override_settings(REBAC_ROW_SCOPE=False), evaluator_scope():
            control = select()
        with override_settings(REBAC_ROW_SCOPE="keys"), evaluator_scope(), count_scopes() as counts:
            plan = rowscope.explain(model, actor, action)
            assert plan["applies"] and not plan["obstacles"] and not plan["delegations"], plan
            assert select() == control == ([expected], {str(expected)}, [expected])
            assert select() == control
        assert counts.dispatched == {
            (kind, action, origin, "lowered"): 2 for origin in ("root", "candidates", "embedded")
        }, counts.dispatched
        with override_settings(REBAC_BOUNDED_WALK="decide"), count_scopes() as counts:
            assert local.held(**question) == control[1]
        assert not counts.dispatched
        assert counts.no_scope == {(kind, action, "candidates", "walk"): 1}

    for reach in (False, True):
        with override_settings(
            REBAC_CONSTANT_ARM_REACH=reach,
            REBAC_EVEN_EXCLUSION_FACTS=reach,
            REBAC_CHECK_ROW_SCOPE=reach,
            REBAC_BOUNDED_WALK=False,
            REBAC_EVALUATOR_SCOPE_REUSE=False,
        ):
            check(NativeParentLinkedRecord, "read", user, ["11", "12"], 11)
            check(NativeParentLinkedRecord, "own", child, ["11", "12"], 12)
            check(NativeParentLinkedBranch, "read", user, ["21", "22"], 22)


def _selection_paths():
    """Exercise every lowerable benchmark union with its fixed targets pinned yes."""
    from rebac import SubjectRef, rowscope
    from rebac.compile import Compiler, read
    from rebac.resources import model_for_resource_type
    from rebac.testing import install_schema
    from tests.benchapp import models as standins

    local = install_schema(standins.POLICY)
    operation = read._Operation.begin(
        local, SubjectRef.of("auth/user", "1"), "default", use_profile=False
    )
    policy = operation.policy
    checked = set()
    path = Compiler._path

    def verify(compiler, key, visits):
        proof = path(compiler, key, visits)
        if visits and compiler.answers:
            assert not proof, (key, visits)
            checked.add(key)
        return proof

    with patch.object(Compiler, "_path", verify):
        for definition in policy.schema.definitions:
            model = model_for_resource_type(definition.resource_type)
            for permission in definition.permissions:
                key = definition.resource_type, permission.name
                if policy.row_plan(key).reason:
                    continue
                answers = dict.fromkeys(policy.program.constant_questions(key), True)
                if answers:
                    assert model is not None, key

                    def reference(key=key, answers=answers):
                        return operation.compiler(operation.verdicts(key), answers=answers)

                    points = policy.row_plan(key).delegations
                    rowscope._Keys(
                        reference(),
                        key,
                        read._model_at(model),
                        sizing=rowscope._Targets(reference, points),
                    )
    assert checked


@contextmanager
def compiler_for(vendor, pg_version=None):
    """Render for ``vendor``; ``pg_version`` also overrides a native PostgreSQL's."""
    if vendor == connection.vendor:
        with patch.object(connection, "pg_version", pg_version) if pg_version else nullcontext():
            yield
        return
    from django.db.backends.postgresql.base import DatabaseWrapper

    db = DatabaseWrapper(connection.settings_dict.copy(), alias="default")
    db.pg_version = pg_version or 170000
    with patch.object(connections._connections, "default", db):
        yield


def _delegated_sizes(actor):
    """A delegated set can share a join or fixed check with a lowered arm."""
    from rebac import backend
    from rebac.compile import read
    from rebac.resources import model_for_resource_type

    op = read._Operation.begin(backend(), actor, "default", use_profile=False)
    for definition in op.policy.schema.definitions:
        for permission in definition.permissions:
            key = definition.resource_type, permission.name
            plan = op.policy.row_plan(key)
            if plan.reason or not plan.delegations:
                continue
            model = model_for_resource_type(key[0])
            for vendor in ("sqlite", "postgresql"):
                with compiler_for(vendor):
                    args = dict(origin="root", alias="default", allow_keep=False)
                    kept, reason, _ = read._scope_statement(
                        op, model, key, mode="keys", reason="", **args
                    )
                    if reason:
                        assert reason == "size", key
                        continue
                    control = read._scope_statement(op, model, key, mode="", reason="mode", **args)[
                        0
                    ]
                    assert len(kept.sql.encode()) <= len(control.sql.encode()), key
                    assert len(kept.params) <= len(control.params), key


# File and folder each have a forward key to a drive. The subtraction
# delegates the folder arm. In shared the direct arm comes first. In split
# only the stored leaf is common, with two uses outside the delegated arm.
# A binding reaches the same pair through a generic pointer.
_SHARED_DRIVE = """
definition auth/user {}
definition auth/group {
    relation member: auth/user
}
definition storage/drive {
    relation editor: auth/group#member | auth/user
    relation owner: auth/user // rebac:field=owner
    permission inspect = (owner + editor)
    permission edit = editor
}
definition storage/folder {
    relation drive: storage/drive // rebac:field=drive
    relation blocked: auth/user
    permission inspect = (drive->inspect - blocked)
}
definition storage/file {
    relation drive: storage/drive // rebac:field=drive
    relation folder: storage/folder // rebac:field=folder
    relation viewer: auth/user | auth/group#member
    relation owner: auth/user // rebac:field=owner
    permission shared = ((drive->inspect + folder->inspect) + viewer)
    permission split = (((drive->edit & owner) + (drive->edit & viewer)) + folder->inspect)
}
definition projects/project_binding {
    relation drive: storage/drive // rebac:field=target
    relation folder: storage/folder // rebac:field=target
    relation viewer: auth/user | auth/group#member
    permission indirect = ((drive->inspect + folder->inspect) + viewer)
}
"""


def _paired_census(templates, shard, total, replay=None):
    """Same policy objects and clock, fresh stores and evaluator scopes on each side."""
    from django.conf import settings
    from django.core.exceptions import EmptyResultSet

    from rebac import testing
    from rebac.compile import ctes, read
    from rebac.schema import parse_zed
    from tests.bench import data
    from tests.benchapp import models as standins

    schema = testing.install_schema(standins.POLICY).schema()
    extra = parse_zed(_SHARED_DRIVE)
    every_link = settings.REBAC_BENCH_POLICY == "every_link"
    bench = data.load(settings.REBAC_BENCH_POLICY, "tiny" if every_link else "small")
    data.build(bench)
    baseline = deque()
    paired = Counter()
    keys = []
    fingerprints = {name: sha256() for name in ("sql", "params", "keys")}
    lookup, remember = read._Operation._kept, read._Operation._remember

    def observe(full, value):
        # Only the final template, never the tentative inputs of a size
        # probe. Include a false/empty template and every lowered key.
        if isinstance(value, (read._Kept, bool)):
            definitions = value.definitions if isinstance(value, read._Kept) else ()
            keys.append((full, tuple(d.template for d in definitions)))

    def hit(op, full, limits=None):
        value = lookup(op, full, limits)
        observe(full, value)
        return value

    def built(op, full, value):
        observe(full, value)
        remember(op, full, value)

    def render(query, alias, observed):
        keys.clear()
        try:
            sql, params = query.query.clone().get_compiler(using=alias).as_sql()
        except EmptyResultSet:
            sql, params = None, ()
        mode = "keys" if settings.REBAC_ROW_SCOPE == "keys" else "compiled"
        cell = mode, connections[alias].vendor
        if replay is not None or not sharing:
            # Preserve order, types, empty renders, repeated lookups and the
            # ordered definition templates. Only fingerprints leave the child.
            fingerprints["sql"].update(ctes.signature(sql or "", (*cell, sql is None)))
            fingerprints["params"].update(ctes.signature("", tuple(params)))
            fingerprints["keys"].update(ctes.signature("", tuple(keys)))
        if replay is not None:
            paired[mode] += 1
        elif sharing:
            original, text, values, expected = baseline.popleft()
            assert cell == original and keys == expected, cell
            assert sql == text and ctes._same_params(params, values), cell
            paired[mode if sql is not None else f"{mode}-empty"] += 1
            paired.update({f"{mode}-{k}": n for k, n in observed.definitions.items()})
        else:
            assert not observed.definitions["hits"]
            baseline.append((cell, sql, params, list(keys)))
        if sql is None:
            raise EmptyResultSet
        return sql, params

    for sharing in (False, True) if replay is None else (bool(replay),):
        testing.install_schema(schema)
        with (
            patch.object(read._Operation, "_kept", hit),
            patch.object(read._Operation, "_remember", built),
            nullcontext()
            if sharing
            else patch.object(read._Operation, "_definitions", lambda *_: ((), (), "")),
        ):
            single, multiple = _census(templates, shard, total, bench, extra, render)
    assert not baseline
    assert paired["compiled"] + paired["compiled-empty"] == 2 * (len(single) + len(multiple))
    assert paired["keys"] + paired["keys-empty"] == 2 * (len(single) + len(multiple))
    digests = {name: digest.hexdigest() for name, digest in fingerprints.items()}
    return (single, multiple, paired, digests) if replay is None else digests


def _census(templates, shard, total, bench, shared_drive, render):
    """Render the selected small-benchmark reads at the installed limits."""
    from django.conf import settings
    from django.core.exceptions import EmptyResultSet

    from rebac import backend, evaluator_scope, rowscope, testing
    from rebac.compile import ctes, read
    from rebac.resources import model_for_resource_type, stores_rows
    from tests.benchapp import models as standins

    policy = read._policy(backend())
    every_link = settings.REBAC_BENCH_POLICY == "every_link"
    # Compare the entire assembled statement once per layout, in addition
    # to the single-scope sample. Prepare on the fixture, render on both
    # vendors. An occurrence is a reference, not a copy of its named size.
    multiple = []
    if shard == 39 % total:
        as_sql = read._Scope.as_sql

        def fragment(scope, compiler, connection):
            # In a mixed statement compare each fallback at its actual
            # use site. Its lowered neighbours can change the outer SQL.
            start = len(templates)
            sql, params = as_sql(scope, compiler, connection)
            if len(templates) > start:
                assert len(templates) == start + 1
                templates[start] = templates[start], sql, params
            return sql, params

        for name, reach in product(("heavy", "light", "outsider", "admin"), (False, True)):
            actor = bench.actor(name)
            record = dict(reader=name, reach=reach, policy=settings.REBAC_BENCH_POLICY)
            controls = {}
            for side, mode in (("control", False), ("current", "keys")):
                with (
                    override_settings(
                        REBAC_ROW_SCOPE=mode,
                        REBAC_CONSTANT_ARM_REACH=reach,
                        REBAC_EVEN_EXCLUSION_FACTS=reach,
                    ),
                    evaluator_scope(),
                ):
                    if every_link:
                        # Capture the scenario's final queryset before list() executes it.
                        with patch.object(bench.profile, "list", create=True) as consume:
                            bench.profile.embedded_twice(bench, actor)
                        (query,) = consume.call_args.args
                    else:
                        runs = (
                            bench.models["workflows.WorkflowRun"].objects.with_actor(actor).scoped()
                        )
                        steps = bench.models["workflows.StepRun"].objects.with_actor(actor).scoped()
                        query = steps.values_list(
                            "pk",
                            Exists(runs.filter(pk=OuterRef("run_id"))),
                            Exists(runs.filter(pk=OuterRef("awaited_run_id"))),
                        )
                    record[side] = {}
                    for vendor in ("sqlite", "postgresql"):
                        with (
                            compiler_for(vendor),
                            testing.count_scopes() as observed,
                            patch.object(read._Scope, "as_sql", fragment),
                        ):
                            templates.clear()
                            sql, params = render(query, "default", observed)
                        scopes = observed.rendered_not_sent
                        assert not observed.dispatched
                        assert sum(scopes.values()) == (2 if every_link else 3)
                        compiled = sum(
                            n
                            for (*_, outcome), n in scopes.items()
                            if outcome.startswith("compiled:")
                        )
                        assert len(templates) == compiled
                        if not mode:
                            controls[vendor] = sql, params, list(templates)
                        else:
                            text, values, originals = controls[vendor]
                            for template, part, binds in templates:
                                index = next(
                                    i for i, item in enumerate(originals) if item[0] == template
                                )
                                _, original, parameters = originals.pop(index)
                                assert part == original
                                assert ctes._same_params(binds, parameters)
                            if all(
                                key[-1].startswith("compiled:") or key[-1] == "witness"
                                for key in scopes
                            ):
                                assert sql == text
                                assert ctes._same_params(params, values)
                        if mode and name == "heavy" and not every_link:
                            assert scopes == {
                                ("workflows/run", "read", "embedded", "compiled:recursion"): 2,
                                ("workflows/step_run", "read", "embedded", "lowered"): 1,
                            }
                        record[side][vendor] = dict(
                            compiled=compiled,
                            sql_bytes=len(sql.encode()),
                            binds=len(params),
                            selects=sql.count("SELECT "),
                            nesting=ctes._levels(sql, [])[0],
                        )
            multiple.append(record)
    if every_link:
        return [], multiple

    eligible, refused = [], []
    for definition in policy.schema.definitions:
        model = model_for_resource_type(definition.resource_type)
        if model is None or not model._meta.managed or not stores_rows(model):
            continue
        for permission in definition.permissions:
            key = definition.resource_type, permission.name
            with patch.object(rowscope, "_row_flag", return_value=False):
                without_flag = rowscope._policy_plan(policy.program, key)
            if not policy.row_plan(key).reason or not without_flag.reason:
                eligible.append((model, permission.name))
            else:
                refused.append((model, permission.name))
    actions = {}
    # Preserve K2's exact lowering sample. Apply the same stride separately
    # to the permissions that always fall back, covering both lists nightly.
    for model, action in eligible[shard::total] + refused[shard::total]:
        actions.setdefault(model, []).append(action)
    # Add the same cases once per layout in every profile. Preserve the
    # positions of the exported permissions, including every nightly shard.
    extra = {
        standins.MODELS["storage.File"]: ["shared", "split"],
        standins.MODELS["projects.ProjectBinding"]: ["indirect"],
    }
    samples = [actions]
    if shard == 39 % total:
        samples.append(extra)

    # Both compilers see the same choices. Only the fixture supplies the
    # candidate identities and data-dependent probes needed for pruning.
    sqlite = connections["default"]
    with compiler_for("postgresql"):
        postgres = connections["default"]

    def native(call):
        def probe(*args, **kwargs):
            with patch.object(connections._connections, "default", sqlite):
                return call(*args, **kwargs)

        return probe

    def pair(alias, build):
        query = build()
        reports = {}
        for db in (sqlite, postgres):
            with (
                patch.object(connections._connections, alias, db),
                testing.count_scopes(using=alias) as observed,
            ):
                templates.clear()
                try:
                    sql, params = render(query, alias, observed)
                except EmptyResultSet:
                    report = dict(outcome="empty", sql_bytes=0, binds=0)
                else:
                    (scope,) = observed.rendered_not_sent
                    report = dict(outcome=scope[-1], sql_bytes=len(sql.encode()), binds=len(params))
                    if scope[-1].startswith("compiled:"):
                        (template,) = templates
                        report["identity"] = sql, params, template
                    if selected is extra:
                        report.update(
                            selects=sql.count("SELECT "),
                            nesting=ctes._levels(sql, [])[0],
                            editors=params.count("editor"),
                            groups=params.count("auth/group"),
                            memberships=params.count("member"),
                        )
                if observed.dispatched:
                    report["error"] = "UnexpectedDispatch"
                assert "error" not in report and query is not None, report
                reports[db.vendor] = report
        reports["sqlite"]["postgresql"] = reports["postgresql"]
        # scope_sizes compares the second return values. Pair the projections
        # here without fetching any rows from either side.
        return reports["sqlite"], (query.model, tuple(query.query.selected))

    records = []
    with (
        patch.object(testing, "_size_read", pair),
        patch.object(read, "_parent_types", native(read._parent_types)),
        patch.object(read, "_profile_probes", native(read._profile_probes)),
        patch.object(read, "_read_profile", native(read._read_profile)),
    ):
        for selected in samples:
            if selected is extra:
                testing.install_schema(shared_drive)
            for names, profiles in (
                (("heavy", "light", "outsider", "admin"), True),
                (("heavy",), False),
            ):
                with override_settings(REBAC_ACTOR_PROFILES=profiles):
                    for record in testing.scope_sizes(
                        selected, map(bench.actor, names), actions=selected
                    ):
                        # _size_batch has paired the same reader, origin and
                        # width. Compare before any record leaves this process.
                        for vendor in ("sqlite", "postgresql"):
                            control, current = record["control"], record["current"]
                            if vendor == "postgresql":
                                control, current = control[vendor], current[vendor]
                            baseline = control.pop("identity", None)
                            if current["outcome"].startswith("compiled:"):
                                sql, params, template = current.pop("identity")
                                assert baseline is not None
                                text, values, key = baseline
                                assert template == key
                                assert sql == text
                                assert ctes._same_params(params, values)
                                current["identical"] = True
                        assert record["equal"] and not record["issues"], record
                        record["same_projection"] = record.pop("equal")
                        record.pop("candidate")  # Identical to current without lifting limits.
                        record["reader"] = names[record["reader"]] if profiles else "unprofiled"
                        records.append(record)
    # Five readers, two row-flag states, two mechanisms, two pruning
    # states, and root, embedded and three candidate widths.
    permissions = sum(len(names) for sample in samples for names in sample.values())
    assert len(records) == permissions * 200 > 0
    return records, multiple


def _profile_costs(readers, page):
    """One cold sequence per side. Only counts leave the process."""
    from contextlib import ExitStack

    from django.db.models.sql.compiler import SQLCompiler
    from django.db.models.sql.query import Query

    from rebac.compile import Compiler, read
    from rebac.testing import count_scopes

    calls = Counter()

    def count(method, name):
        def counted(*args, **kwargs):
            calls[name] += 1
            return method(*args, **kwargs)

        return counted

    results = {}
    for sharing in (False, True):
        read.reset()
        totals = Counter()
        report = results["on" if sharing else "off"] = {}
        with ExitStack() as stack:
            if not sharing:
                stack.enter_context(
                    patch.object(read._Operation, "_definitions", lambda *_: ((), (), ""))
                )
            for owner, method, name in (
                (Query, "build_filter", "filters"),
                (Query, "clone", "clones"),
                (Compiler, "__init__", "compilers"),
                (SQLCompiler, "__init__", "django_compilers"),
            ):
                stack.enter_context(
                    patch.object(owner, method, count(getattr(owner, method), name))
                )
            for index, actor in enumerate(readers, 1):
                calls.clear()
                with count_scopes() as counts:
                    page(actor)
                calls.update(counts.statements)
                calls.update({f"definition_{k}": v for k, v in counts.definitions.items()})
                if index == 2:
                    report["B"] = dict(calls)
                size = {k: calls.pop(k) for k in ("bytes", "entries")}
                totals.update(calls)
                if index in (2, 4, 8):
                    report[str(index)] = {**totals, **size}
        if not sharing:
            assert totals["definition_hits"] == totals["definition_builds"] == 0
    read.reset()
    return results


def _profiles():
    """Run the tiny scenarios for eight genuinely distinct reference profiles."""
    from django.conf import settings

    from rebac import SubjectRef, evaluator_scope
    from rebac.compile import read
    from rebac.testing import install_schema
    from tests.bench import data
    from tests.benchapp import models as standins

    local = install_schema(standins.POLICY)
    bench = data.load(settings.REBAC_BENCH_POLICY, "tiny")
    data.build(bench)
    readers = {}
    cast = ["heavy", "light", "outsider", "admin", "teams", "sparse", "author"]
    with evaluator_scope():
        for actor in (
            *(bench.actor(name) for name in cast),
            *(
                SubjectRef.of(bench.user_type, str(i))
                for i in range(bench.cast.background + 1, bench.rows[bench.user] + 1)
            ),
        ):
            profile = read._Operation.begin(local, actor, "default").profile
            if profile is not None:
                readers.setdefault(profile, actor)
            if len(readers) == 8:
                break
    assert len(readers) == 8

    def page(actor):
        # A fresh reader page must also pay for first sample discovery.
        bench._samples.clear()
        for scenario in bench.profile.SCENARIOS.values():
            with evaluator_scope():
                scenario(bench, actor)

    results = {}
    for mode in (False, "keys"):
        with override_settings(REBAC_ROW_SCOPE=mode):
            results[str(mode)] = _profile_costs(readers.values(), page)
    return results


def _benchmark(record):
    from django.conf import settings

    from rebac import (
        ObjectRef,
        RelationshipTuple,
        SubjectRef,
        evaluator_scope,
        system_context,
        walk,
    )
    from rebac._id import integer_primary_key
    from rebac.compile import read
    from rebac.testing import count_scopes, install_schema
    from tests.bench import data
    from tests.benchapp import models as standins

    install_schema(standins.POLICY)
    policy = settings.REBAC_BENCH_POLICY
    data.build(data.load(policy, "tiny"))

    def scenarios(bench):
        for scenario in bench.profile.SCENARIOS.values():
            for who in ("heavy", "light", "outsider", "admin"):
                with evaluator_scope():
                    scenario(bench, bench.actor(who))

    def fallbacks(counts):
        found = Counter()
        for (kind, action, _, outcome), n in counts.dispatched.items():
            if outcome.startswith("compiled:"):
                found[f"{kind}#{action} {outcome.removeprefix('compiled:')}"] += n
        return found

    w4 = {}
    for mode in (False, "keys", True, "always", "named"):
        bench = data.load(policy, "tiny")
        with (
            override_settings(REBAC_ROW_SCOPE=mode),
            record(str(mode)) as dispatched,
            count_scopes() if mode == "keys" else nullcontext() as counts,
        ):
            scenarios(bench)
        if mode is False:
            control = Counter(dispatched)
        if mode == "keys":
            w4["after"] = fallbacks(counts)
            # Pair actual dispatches too. Skip the three proved-empty roots
            # by matching occurrences instead of zipping all statements.
            fallback = Counter(
                event["statement"]
                for event in map(json.loads, counts.json_lines().splitlines())
                if event.get("outcome", "").startswith("compiled:")
            )
            for item in dispatched:
                digest, _, keys = item
                if fallback[digest]:
                    assert keys and control[item] > 0
                    control[item] -= 1
                    fallback[digest] -= len(keys)
            assert not any(fallback.values()) and w4["after"]
    _delegated_sizes(bench.actor("heavy"))

    # Feed -> Channel -> Integration is the existing two-link primary key.
    # Exercise it separately from the frozen scenarios, which never select a feed.
    feed = standins.MODELS["posts.Feed"]
    link = feed._meta.pk
    assert link.target_field.remote_field.parent_link
    assert integer_primary_key(feed, "pk") is link
    with patch.object(link.target_field.remote_field, "parent_link", False):
        assert integer_primary_key(feed, "pk") is None
    pk = feed._base_manager.order_by("pk").values_list("pk", flat=True).first()
    assert pk is not None
    # This permission follows both links to the grandparent's transfer permission.
    action = "write__owner"
    selection = (
        feed.objects.with_actor(bench.actor("admin"))
        .with_action(action)
        .filter(pk=pk)
        .values_list("pk", flat=True)
    )
    query = selection.query
    assert read._known_identities(feed, query.resolve_ref("pk"), query.where, "default") == (pk,)
    with override_settings(REBAC_ROW_SCOPE=False):
        with patch.object(read, "_known_identities", return_value=None):
            control = list(selection.all())
        assert list(selection.all()) == control == [pk]

    # Replay the old walk's direct-column restriction against the same rows.
    # Start each plan from the policy, without a kept decision from the other run.
    identity = walk._integer_identity

    def direct_only(*args):
        field = identity(*args)
        return None if field is not None and field.is_relation else field

    with override_settings(REBAC_ROW_SCOPE="keys"):
        for phase, resolve in (("before", direct_only), ("after", identity)):
            read.reset()
            with patch.object(walk, "_integer_identity", resolve):
                if phase == "before":
                    with count_scopes() as counts:
                        scenarios(data.load(policy, "tiny"))
                    w4[phase] = fallbacks(counts)
                with count_scopes() as counts:
                    assert list(selection.all()) == control
                w4[phase + "_feed"] = fallbacks(counts)
                outcome = "compiled:backing" if phase == "before" else "lowered"
                assert counts.dispatched == {("posts/feed", action, "root", outcome): 1}, (
                    counts.dispatched
                )

    # Exercise the new census shape separately from the frozen dispatches.
    # Only the group grants access. The third file's folder denies this reader.
    local = install_schema(_SHARED_DRIVE)
    reader = bench.actor("outsider")
    group = ObjectRef("auth/group", "900001")
    files = standins.MODELS["storage.File"]
    folders = standins.MODELS["storage.Folder"]
    drives = standins.MODELS["storage.Drive"]
    with system_context(reason="separate direct, inherited and blocked group grants"):
        drives._base_manager.filter(pk__in=[1, 2]).update(owner_id=None)
        folders._base_manager.filter(pk__in=[1, 2]).update(drive_id=1)
        files._base_manager.filter(pk=1).update(
            drive_id=1, folder_id=None, owner_id=reader.subject_id
        )
        files._base_manager.filter(pk=2).update(drive_id=2, folder_id=1)
        files._base_manager.filter(pk=3).update(drive_id=2, folder_id=2)
        local.write_relationships(
            [
                RelationshipTuple(group, "member", reader),
                RelationshipTuple(
                    ObjectRef("storage/drive", "1"), "editor", SubjectRef(group, "member")
                ),
                RelationshipTuple(ObjectRef("storage/folder", "2"), "blocked", reader),
            ]
        )
    for action in ("shared", "split"):
        key = "storage/file", action
        op = read._Operation.begin(local, reader, "default", use_profile=False)
        kept, reason, _ = read._scope_statement(
            op, files, key, mode="keys", origin="root", alias="default", reason="", allow_keep=False
        )
        assert not reason
        (editors,) = [d for d in kept.definitions if "editor" in d.params]
        (members,) = [
            d
            for d in kept.definitions
            if "auth/group" in d.params and "editor" not in d.params and "viewer" not in d.params
        ]
        assert members.name in editors.sql
        assert kept.params.count("editor") == 1
        assert kept.params.count("member") == 3  # one definition and two subject suffixes
        control = None
        for mode in (False, "keys"):
            with override_settings(REBAC_ROW_SCOPE=mode, REBAC_ACTOR_PROFILES=False):
                rows = (
                    files.objects.with_actor(reader)
                    .with_action(action)
                    .values_list("pk", flat=True)
                )
                raw = connection.connection
                limit = sqlite3.SQLITE_LIMIT_EXPR_DEPTH
                previous = raw.getlimit(limit)
                try:
                    if mode:
                        raw.setlimit(limit, kept.row_size.height)
                    with count_scopes() as counts:
                        found = set(rows.order_by("pk"))
                    if mode:
                        assert counts.dispatched == {(*key, "root", "lowered"): 1}
                finally:
                    raw.setlimit(limit, previous)
                if control is None:
                    control = found
                assert found == control
                assert found & {1, 2, 3} == {1, 2}
                assert set(rows.scoped()) == found
                assert local.held(
                    subject=reader, action=action, resource_type=key[0], ids=["1", "2", "3"]
                ) == {"1", "2"}
    return w4


def _plans(record):
    """Plan inputs on small fixtures, without the PostgreSQL planner or scale loads."""
    from rebac import ObjectRef, RelationshipTuple, SubjectRef, evaluator_scope
    from rebac.testing import install_schema
    from tests import test_scope_plans as plans
    from tests.testapp.models import Attachment, Folder, ScopeMessage, ScopePart

    with override_settings(
        REBAC_USER_TYPE="scale/django_user", REBAC_GROUP_TYPE="scale/django_group"
    ):
        _capture_probes(record)
        plans._scope_read_cost_fixture(messages=8, parts=16, sparse=True)
        with record("targets"):
            for name, rows in plans._scope_read_cost_queries().items():
                rows.count() if name == "root_count" else list(rows)
            for actor in (plans.MEMBER, plans.ADMIN):
                attachments = Attachment.objects.with_actor(actor)
                messages = ScopeMessage.objects.with_actor(actor)
                parts = ScopePart.objects.with_actor(actor)
                for rows in (
                    attachments.filter(label=""),
                    attachments.filter(content_type_id=1),
                    attachments.filter(content_type_id__in=[1]),
                    attachments.filter(object_id=F("pk")),
                    parts.filter(fragment_id=F("message__thread_id")),
                    parts.filter(fragment_id__in=range(1, 5)),
                    parts.filter(message_id__in=range(1, 10)),
                    parts.filter(message_id__in=range(1, 258)),
                    *(messages.filter(pk__in=range(1, limit + 1)) for limit in (4, 5, 256)),
                ):
                    list(rows.scoped())

        local = plans._policy()
        team, large = (SubjectRef.of("auth/user", who) for who in ("team", "large"))
        local.write_relationships(
            [
                RelationshipTuple(ObjectRef("auth/group", "team"), "member", team),
                RelationshipTuple(
                    ObjectRef("scope/thread", "1"),
                    "group",
                    SubjectRef.of("auth/group", "team", "member"),
                ),
                RelationshipTuple(ObjectRef("scope/thread", "2"), "direct", large),
            ]
        )
        arrow = plans.SCHEMA.replace(
            "((admin->member + direct) + group) + thread->read", "thread->read"
        )
        for shape, schema in (
            ("single", plans.SCHEMA),
            ("shared", plans._shared_schema(plans.SCHEMA)),
            ("arrow", arrow),
        ):
            install_schema(schema)
            with record(shape):
                for actor in (plans.ADMIN, plans.MEMBER, team, large):
                    for inside in (False, True):
                        with evaluator_scope() if inside else nullcontext():
                            for rows in plans._queries(actor, embedded=shape == "shared").values():
                                list(rows.scoped())
                            for narrow in (True, False):
                                rows = ScopePart.objects.with_actor(actor)
                                if narrow:
                                    rows = rows.filter(fragment_id__in=range(1, 105))
                                if shape == "shared":
                                    rows = rows.filter(
                                        Exists(
                                            ScopePart.objects.with_actor(actor).filter(
                                                pk=OuterRef("pk")
                                            )
                                        )
                                    )
                                rows.count()
                                list(rows.order_by("id").values_list("id", "message_id")[:50])

        old = install_schema(plans.SCHEMA)
        with record("embedded"):
            for repeats in (1, 4, 16):
                rows = ScopePart.objects.with_actor(team).filter(fragment_id__in=range(1, 105))
                for _ in range(repeats):
                    rows = rows.filter(
                        Exists(
                            ScopeMessage.objects.with_actor(team).filter(pk=OuterRef("message_id"))
                        )
                    )
                list(rows.values_list("id", flat=True))
            for last in (plans.ADMIN, SubjectRef.of("auth/user", "denied")):
                rows = ScopePart.objects.with_actor(plans.ADMIN)
                for n, actor in enumerate((plans.ADMIN, plans.ADMIN, last)):
                    child = ScopeMessage.objects.with_actor(actor).filter(pk=OuterRef("message_id"))
                    rows = rows.annotate(**{f"allowed_{n}": Exists(child)})
                list(rows.scoped())
            gate = old.queryset_filter(
                model=ScopePart, subject=plans.ADMIN, action="read", using="default"
            )
            install_schema(plans.SCHEMA + "\ndefinition scope/extra {}")
            rows = ScopePart.objects.with_actor(plans.ADMIN).filter(gate).scoped()
            rows.count()
            rows.exists()

        install_schema("""
            definition auth/user {}
            definition blog/folder {
                relation parent: blog/folder // rebac:field=parent
                relation viewer: auth/user
                permission local = viewer
                permission read = (parent->read + parent->local)
                permission inspect = parent->local
            }
        """)
        with record("aliases"):
            rows = Folder.objects.with_actor(plans.MEMBER).scoped()
            for _ in range(3):
                list(rows.order_by("pk").values_list("pk", flat=True))
                rows = Folder._base_manager.filter(Exists(rows.filter(pk=OuterRef("pk"))))
        _scope_variants(record)


def _scope_variants(record):
    from rebac import ObjectRef
    from rebac.testing import install_schema
    from tests.test_scope_plans import ADMIN, MEMBER, SCHEMA, _shared_schema
    from tests.testapp.models import Folder, Post, ScopePart, TreeNode

    message = "((admin->member + direct) + group) + thread->read"
    with record("algebra"):
        for schema in (SCHEMA, _shared_schema(SCHEMA)):
            for expression in (
                "admin->member + blocked",
                "admin->member - blocked",
                "admin->member & approved",
                "(admin->member - blocked) & approved",
            ):
                local = install_schema(
                    "use expiration\ncaveat enabled(ok bool) { ok }\n"
                    + schema.replace(
                        "permission read = " + message,
                        "relation blocked: auth/user | auth/user with enabled with expiration\n"
                        "relation approved: auth/user:*\npermission read = " + expression,
                    )
                )
                list(
                    ScopePart.objects.with_actor(ADMIN)
                    .order_by("fragment_id")
                    .values_list("fragment_id", flat=True)
                )
                local.check_access(
                    subject=ADMIN, action="read", resource=ObjectRef("scope/part", "2")
                )
            install_schema(
                "use expiration\n"
                + schema.replace(
                    "relation direct: auth/user | auth/group#member",
                    "relation direct: auth/user | auth/group#member with expiration",
                )
            )
            rows = ScopePart.objects.with_actor(ADMIN).scoped()
            rows.count()
            rows.exists()

        uniform = (
            _shared_schema(SCHEMA)
            .replace(
                "relation direct: auth/user | auth/group#member",
                "relation direct: auth/user | auth/user with enabled | auth/group#member",
            )
            .replace("(admin->member + direct) + group", "authenticated - admin->member", 1)
        )
        uniform = uniform.replace(message, "admin->member + thread->read")
        for schema in (uniform, uniform.replace("rebac:const=admin", "rebac:const=other", 1)):
            install_schema("caveat enabled(ok bool) { ok }\n" + schema)
            list(
                ScopePart.objects.with_actor(ADMIN)
                .order_by("fragment_id")
                .scoped()
                .values_list("fragment_id", flat=True)
            )

    with record("recursive"):
        local = install_schema("""
            definition auth/user {}
            definition cost/group { relation member: auth/user | cost/group#member | cost/group }
            definition blog/post {
                relation viewer: auth/user
                relation group: cost/group#member
                permission denied = group
                permission exclusion = viewer - group
            }
        """)
        for action in ("denied", "exclusion"):
            local.check_access(subject=MEMBER, action=action, resource=ObjectRef("blog/post", "1"))
            list(Post.objects.with_actor(MEMBER).with_action(action).values_list("pk", flat=True))
        install_schema("""
            definition auth/user {}
            definition blog/folder {
                relation viewer: auth/user
                relation grand: blog/folder // rebac:field=parent__parent
                permission read = (viewer + grand->read)
            }
        """)
        rows = Folder.objects.with_actor(MEMBER)
        for limit in (4, 5, 256):
            list(rows.filter(pk__in=range(1, limit + 1)).scoped())
        list(rows.filter(name="f").scoped())
        list(rows.filter(is_active=True).scoped())

    with record("diamond"):
        for levels in (4, 9):
            for branching in (False, True):
                lines = [
                    "definition auth/user {}",
                    "definition blog/folder {",
                    "relation parent: blog/folder // rebac:field=parent",
                    "relation viewer: auth/user",
                ]
                for n in range(levels):
                    expr = f"viewer + parent->p{n + 1}"
                    if branching:
                        expr = f"({expr}) + parent->q{n + 1}"
                    lines += [f"permission p{n} = {expr}", f"permission q{n} = p{n} + viewer"]
                lines += [
                    f"permission p{levels} = viewer",
                    f"permission q{levels} = viewer",
                    "permission read = p0",
                    "}",
                ]
                install_schema("\n".join(lines))
                rows = Folder.objects.with_actor(ADMIN)
                list((rows.filter(name="level-1") if branching else rows).scoped())

    with record("nonunique"), patch.object(Folder._meta, "rebac_id_attr", "name", create=True):
        install_schema("""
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
        for action in ("read", "excluded"):
            list(Post.objects.with_actor(ADMIN).with_action(action).values_list("pk", flat=True))

    with record("lineage"):
        for scoped in (False, True):
            binding = {"path": "path", "parent": "parent", "width": 6}
            if scoped:
                binding["scope"] = ["space", "zone"]
            local = install_schema(f"""definition auth/user {{}}
            definition tree/node {{
                relation viewer: auth/user
                relation lineage: tree/node // rebac:lineage={json.dumps(binding)}
                permission read = lineage->viewer
            }}""")
            list(TreeNode.objects.with_actor(MEMBER).values_list("pk", flat=True))
            for depth in (3, 19):
                local.check_access(
                    subject=MEMBER, action="read", resource=ObjectRef("tree/node", str(depth))
                )


def _capture_probes(record):
    """The complete, partial, negated, write and caveat probes of test_capture_plans."""
    from rebac import ObjectRef, RelationshipTuple, SubjectRef
    from rebac.models import active_relationship_model
    from rebac.testing import install_schema
    from rebac.types import RelationshipFilter

    owner = active_relationship_model().objects.all()
    local = install_schema("""
        definition width/person {}
        definition width/doc { relation reader: width/person }
    """)
    local.write_relationships(
        [
            RelationshipTuple(
                ObjectRef("width/doc", doc), "reader", SubjectRef.of("width/person", person)
            )
            for doc, person in (("one", "alice"), ("two", "bob"))
        ]
    )
    complete = Q(
        resource_type="width/doc",
        resource_id="one",
        subject_type="width/person",
        subject_id="alice",
    )
    with record("wire"):
        for condition in (
            complete,
            Q(resource_type="width/doc", resource_id="missing"),
            Q(subject_type="width/person", subject_id="missing"),
            Q(
                resource_type="width/doc",
                resource_id="one",
                subject_type="width/person",
                subject_id="bob",
            ),
            Q(resource_type="width/doc", resource_id=Value("one")),
            Q(resource_type="width/doc", resource_id=Value("missing")),
            ~complete,
            complete | Q(resource_id="two"),
            ~(complete | Q(resource_id="two")),
            Q(resource_type="width/doc", resource_id=F("relation")),
            Q(
                ("resource_type", "width/doc"),
                ("resource_type", "other/doc"),
                ("resource_id", "one"),
            ),
            Q(pk=1) & ~Q(resource_type="width/doc", resource_id="one", subject_id="missing"),
        ):
            list(owner._read_projection(condition).order_by("pk"))

    local = install_schema("""
        definition cost/person {}
        definition cost/group { relation member: cost/person }
    """)
    group = ObjectRef("cost/group", "root")
    facts = [
        RelationshipTuple(group, "member", SubjectRef.of("cost/person", str(i))) for i in range(4)
    ]
    with record("captures"):
        local.write_relationships(facts)
        local.write_relationships(reversed(facts))
        local.delete_relationship(facts[-1])
        local.delete_relationships(RelationshipFilter(resource_type="cost/group"))

    doc = ObjectRef("cost/doc", "one")
    user = SubjectRef.of("auth/user", "1")
    for kind in ("arrows", "sets"):
        local = install_schema("""
            caveat flag(on bool, n int) { on && n >= -1 }
            definition auth/user {}
            definition cost/group { relation member: auth/user | cost/group#member with flag }
            definition cost/doc {
                relation reader: auth/user with flag | cost/group#member
                relation grp: cost/group with flag
                permission read = (reader + grp->member)
            }
        """)
        arrow = kind == "arrows"
        facts = [
            RelationshipTuple(
                doc if arrow else group,
                "grp" if arrow else "member",
                SubjectRef.of("cost/group", f"g{i}", "" if arrow else "member"),
                caveat_name="flag",
                caveat_context={"n": i},
            )
            for i in range(2)
        ]
        facts.append(
            RelationshipTuple(doc, "reader", user, caveat_name="flag", caveat_context={"n": -1})
        )
        if not arrow:
            facts.append(
                RelationshipTuple(doc, "reader", SubjectRef.of("cost/group", "root", "member"))
            )
        local.write_relationships(facts)
        with record(kind):
            local.check_access(subject=user, action="read", resource=doc)
        owner.delete()

    local = install_schema("""
        caveat flag(on bool) { on }
        definition auth/user {}
        definition cost/group { relation member: auth/user | auth/user with flag | cost/group#member }
        definition cost/doc {
            relation reader: auth/user | auth/user with flag | cost/group#member
            permission read = reader
        }
    """)
    local.write_relationships(
        [
            RelationshipTuple(ObjectRef("cost/group", "child"), "member", user, caveat_name="flag"),
            RelationshipTuple(group, "member", SubjectRef.of("cost/group", "child", "member")),
            RelationshipTuple(doc, "reader", SubjectRef.of("cost/group", "root", "member")),
        ]
    )
    with record("nested"):
        local.check_access(subject=user, action="read", resource=doc)


if __name__ == "__main__":
    print(json.dumps(_capture(*sys.argv[1:]), sort_keys=True))
    sys.exit()


# ec0bd128, before factoring predicate.py. Each value pairs the dispatch count
# with the digest of (SQL digest, parameter digest) pairs in dispatch order.
# L3 skips the three empty keys roots in changes (heavy, light, outsider).
# L10 lowers the three keys project selections in tasks (heavy, light,
# outsider), delegating source_proposal->read_track. The task reads still compile.
# W1 shares the live fixed checks and shortens positive key references.
# W1 changed only the two bench keys digests. D1 orders held candidates
# by wire ID, changing the binds in all bench modes at the same counts.
# #149 compares generic content types as scalar subqueries, changing the
# targets and bench digests at the same counts. #153 compiles a read the
# admin's constant grants cover to its fence alone, changing the plans arrow,
# shared and single and all bench digests at the same counts.
_PARENT = {
    "plans": {
        "denormalized": {
            "algebra": [52, "c1742f22454b0e725986e3dded4acb3041cc397230d9aa31e673f8bac6204ce7"],
            "aliases": [3, "ee9f042d38a2ebcdcec9fe6004538898c54bd202fc4e2d96b2375d91e3e5a89a"],
            "arrow": [53, "8333966a369a44e6916484e9ba9bd2287fde1b198ca7e273b5a5cec334e0ef40"],
            "arrows": [6, "8ef80f4a93cb25afdc0dd0010baa9635caa4aa2bb92650b14a29ea148e660da2"],
            "captures": [8, "f8053324a27e857bcae098c869d0ca0293324df408e4a01eaa95d20af103501e"],
            "diamond": [8, "d4a38c538197ec8dfc64ecf6e6c02a6b2e4c75aca5c82602126fb86906076870"],
            "embedded": [8, "a8389ac7ddef9f9e50c9ddb7e0de014c9fab13ac0b562bcae03c482a8ae1af6d"],
            "lineage": [8, "b5bfb17d43c1cfe68084e86222ed9664451a76804dc51b39b3d58cee4c176f35"],
            "nested": [6, "bec2d68e4a6982f22927c86d58239a8ee52d56b63df45843dab4604b8890cb66"],
            "nonunique": [3, "bd03bb9fe871c87c3de2ebe82c949b4cee5e72933ac5c1814d7b75b8cdf1a327"],
            "recursive": [13, "2dbc2be3012fb1a67b1d37dfc94a0096af45e965a7a6d97f9338d00d818d1d7e"],
            "sets": [6, "8ef80f4a93cb25afdc0dd0010baa9635caa4aa2bb92650b14a29ea148e660da2"],
            "shared": [53, "f613f1daa01b84fd99902dda1422187ba23552db3307de0c06b11a670959d019"],
            "single": [53, "75fcb854caf54fd1a48fb78c48286dd491efcc36e5084a661fc3c38d5573d23e"],
            "targets": [26, "9cc39e5ba4b3bfd0a92c38544d979dd986f1aace2fbf5a1b3751f0e27a69ebda"],
            "wire": [12, "55e551edd952a4d46d2dc276891182ab3d806a67edb79b77182f1b843ea3c6fc"],
        },
        "registry": {
            "algebra": [52, "fee5ea796a7bd54ee3b641510275c1ba4972ac9eaabf8d284c545e26928894f6"],
            "aliases": [3, "4e5fab485caf8fabc9eb43e01be83ead6724e85d2c1e22029b71cbe528ea192f"],
            "arrow": [53, "34d7c424a42de6e6d3e0f1d52a6d459e72dfed6dfe32c8906709b2d71453f5ca"],
            "arrows": [6, "7acc5ceaae4fc43214ff848a563df397e26dad787ecf1ffde6b1bbe17fed0e14"],
            "captures": [11, "c53a989d1d92a4d769ea72eac979f405f463ad795df6bad4dba764569a568693"],
            "diamond": [8, "ab6f37b0031aed6ac7901853ae1a2dcf5fb43836027851c87073add57862e5a4"],
            "embedded": [8, "38c7bbf4fa8964abd22e4e70fb4b719c621ba6adf26584145161085724d805b6"],
            "lineage": [8, "6ccc3aba615a36dc8eceeeebdccde9d7e7f3f66d10c34b42b36f50692e244a3d"],
            "nested": [6, "2efc02e810df845f63e40ba32a120c476089b206148425f35076c4d08c934fe6"],
            "nonunique": [3, "bd03bb9fe871c87c3de2ebe82c949b4cee5e72933ac5c1814d7b75b8cdf1a327"],
            "recursive": [13, "b0fe7ef746ee179bd44d53e1162bcfd5298adb5b902198a7ba4681cb11a4d848"],
            "sets": [6, "7acc5ceaae4fc43214ff848a563df397e26dad787ecf1ffde6b1bbe17fed0e14"],
            "shared": [53, "2ae52680628a13ac74b1fb05e2e822423b42f8081dfd0595b0d8d7901532ac44"],
            "single": [53, "25cba2ad491b718cc45b2cc52c2ef59e1f723274681fbfdc95b654590702b69b"],
            "targets": [26, "fe50381ee61a6ec6da40c479df3caa7bfe06e655b18dfb4f7f10c15582496bbb"],
            "wire": [12, "3071609ddfb9e11c6510ba767d8447dc19da3297daa2de8b67262c810de5d167"],
        },
    },
    "bench": {
        "denormalized": {
            "False": [230, "1c62ba248f082f179f0fa60dbb5561b7c7dc1851a415770300fe4027775727bb"],
            "True": [225, "7df726429111f57e00de266968cad9e3648bb74d51bf7d96ff435ad2ccf03a37"],
            "always": [225, "7df726429111f57e00de266968cad9e3648bb74d51bf7d96ff435ad2ccf03a37"],
            "keys": [227, "a8822fa9c0eea603b0625285941ee8810810e593a3d2f5659d4098adf01ace00"],
            "named": [230, "1c62ba248f082f179f0fa60dbb5561b7c7dc1851a415770300fe4027775727bb"],
        },
        "registry": {
            "False": [230, "07483aee63d7c3d4f8b8d25ce613faff63196d790d5213b287ff171b3148b94e"],
            "True": [225, "258a248c6978da2946cbafa71fbebb1c37c66a5b46c38a48d09f688e0fbeee4a"],
            "always": [225, "258a248c6978da2946cbafa71fbebb1c37c66a5b46c38a48d09f688e0fbeee4a"],
            "keys": [227, "90db79ffb03a6dd5eeab3b826130b56c983b4498a63c62ad9723da4cfe71bd1e"],
            "named": [230, "07483aee63d7c3d4f8b8d25ce613faff63196d790d5213b287ff171b3148b94e"],
        },
    },
}


@pytest.mark.parametrize(
    "project",
    [
        pytest.param(
            "bench",
            marks=pytest.mark.contract(
                "SURF.held-equals-check",
                "COST.check-statements",
                "COST.scope-one-predicate",
                "KEYS.structure",
                "KEYS.delegated-target",
            ),
        ),
        pytest.param(
            "plans",
            marks=pytest.mark.contract(
                "COST.distinct-id-sets",
                "COST.shared-subscopes",
                "COST.correlated-membership",
                "COST.caveat-one-query",
                "COST.stale-statistics-writes",
                "COST.constant-witness",
                "COST.bounded-pk-read",
                "COST.exact-generic-pruning",
                "COST.recursive-size-data-independent",
            ),
        ),
    ],
)
def test_parent_statements(settings, project, tmp_path):
    # PR runs default and keys for each layout. Check the same frozen values
    # under both seeds without another build of either project's fixtures.
    layout = settings.SPEC_LAYOUT
    seed = "1" if settings.SPEC_MECHANISMS == "keys" else "0"
    output = subprocess.check_output(
        [sys.executable, "-m", "spec.test_row_keys_shapes", project, layout],
        env={**os.environ, "PYTHONHASHSEED": seed},
        cwd=Path(__file__).resolve().parents[1],
        text=True,
    )
    groups = json.loads(output)
    if project == "bench":
        fallbacks = groups.pop("w4")
        (tmp_path / "w4.json").write_text(
            json.dumps(fallbacks, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
        )
    expected = _PARENT[project][layout]
    changed = {k: v for k, v in groups.items() if v != expected.get(k)}
    assert groups == expected, f"seed {seed}\n{json.dumps(changed, sort_keys=True, indent=2)}"


@pytest.mark.contract(
    "SURF.permission-expression-equals-scope",
    "SEM.lineage-chain",
    "SURF.held-many",
    "COST.exact-generic-pruning",
    "KEYS.structure",
)
def test_statement_hash_seeds(settings):
    if connection.vendor != "sqlite":
        pytest.skip("the SQLite cells run both renderers")
    runs = [
        json.loads(
            subprocess.check_output(
                [
                    sys.executable,
                    "-m",
                    "spec.test_row_keys_shapes",
                    "columns",
                    settings.SPEC_LAYOUT,
                ],
                env={**os.environ, "PYTHONHASHSEED": str(seed)},
                cwd=Path(__file__).resolve().parents[1],
            )
        )
        for seed in (0, 1, 2)
    ]
    differences = [
        (seed, group, field)
        for seed, run in enumerate(runs[1:], 1)
        for group, fields in runs[0].items()
        for field, value in fields.items()
        if run[group][field] != value
    ]
    assert not differences, differences


@pytest.mark.contract("COST.caches-bounded", "COST.distinct-id-sets")
def test_tiny_profiles(settings, record_property):
    if connection.vendor != "sqlite" or settings.SPEC_MECHANISMS != "keys":
        pytest.skip("the SQLite keys cell measures both modes")
    if spec_settings.SPEC_PROFILE != "nightly":
        # A measurement with no assertion beyond its own cast. The paired
        # sharing rule that gates C3 runs in the census on every profile.
        pytest.skip("nightly records the 2, 4 and 8 profile measurements")
    output = subprocess.check_output(
        [sys.executable, "-m", "spec.test_row_keys_shapes", "profiles", settings.SPEC_LAYOUT],
        env={**os.environ, "PYTHONHASHSEED": "0"},
        cwd=Path(__file__).resolve().parents[1],
        text=True,
    )
    record_property("spec.tiny_profiles", json.dumps(json.loads(output), sort_keys=True))


@pytest.mark.contract(
    "KEYS.structure", "KEYS.size-record", "KEYS.delegated-target", "KEYS.fallback"
)
@pytest.mark.parametrize(
    ("layout", "shard", "stride"),
    # Nightly has a SQLite keys job per layout. The single PR job must cover
    # both. Offset 39 includes a flag-sensitive permission and W1 overruns.
    [(spec_settings.SPEC_LAYOUT, shard, 16) for shard in range(16)]
    if spec_settings.SPEC_PROFILE == "nightly"
    else [(layout, 39, 64) for layout in ("denormalized", "registry")],
)
def test_lowered_benchmark_sizes(settings, layout, shard, stride, tmp_path, record_property):
    if connection.vendor != "sqlite" or settings.SPEC_MECHANISMS != "keys":
        pytest.skip("the SQLite keys cells run both renderers")
    projects = ("census", "every_link") if shard == 39 % stride else ("census",)
    records = []
    for project in projects:
        command = [
            sys.executable,
            "-m",
            "spec.test_row_keys_shapes",
            project,
            layout,
            str(shard),
            str(stride),
        ]
        output = subprocess.check_output(
            command,
            env={**os.environ, "PYTHONHASHSEED": "0"},
            cwd=Path(__file__).resolve().parents[1],
        )
        single, multiple, paired, expected = json.loads(output)
        if project == "census" and shard == 39 % stride and spec_settings.SPEC_PROFILE == "nightly":
            # Each replay is a whole census shard. PR and dev keep the cheap
            # cross-seed checks (test_statement_hash_seeds, the frozen digests
            # under seed 1) and the in-process sharing pair above.
            for seed, sharing in (("1", "0"), ("2", "1")):
                replay = subprocess.check_output(
                    [*command, sharing],
                    env={**os.environ, "PYTHONHASHSEED": seed},
                    cwd=Path(__file__).resolve().parents[1],
                )
                assert json.loads(replay) == expected, (layout, seed)
        record_property(f"spec.paired_{project}", json.dumps(paired, sort_keys=True))
        records.extend(single)
        if shard == 39 % stride:
            assert len(multiple) == 8
            (tmp_path / f"{project}-multiple.json").write_text(
                json.dumps(multiple, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
            )
        for row in multiple:
            for vendor in ("sqlite", "postgresql"):
                control, current = row["control"][vendor], row["current"][vendor]
                assert current["binds"] <= control["binds"], row
                assert current["sql_bytes"] <= control["sql_bytes"], row
    (tmp_path / "sizes.json").write_text(json.dumps(records, sort_keys=True) + "\n")
    overruns = []
    for row in records:
        for vendor in ("sqlite", "postgresql"):
            control, current = row["control"], row["current"]
            if vendor == "postgresql":
                control, current = control[vendor], current[vendor]
            if "editors" in control:
                assert current["outcome"].startswith("lowered"), row
                if not row["pruned"]:
                    # One membership body and its two subject-set uses.
                    assert current["editors"] == 1, row
                    assert current["groups"] == current["memberships"] == 3, row
            if current["outcome"].startswith("lowered") and (
                current["binds"] > control["binds"] or current["sql_bytes"] > control["sql_bytes"]
            ):
                overruns.append((vendor, row))
    assert len(overruns) == 0, overruns[:1]


@pytest.mark.contract("KEYS.structure", "KEYS.origin", "IDENT.id-attr-scalar", "SEM.field-forward")
def test_parent_link_scopes(settings):
    subprocess.run(
        [sys.executable, "-m", "spec.test_row_keys_shapes", "parent-links", settings.SPEC_LAYOUT],
        env={**os.environ, "PYTHONHASHSEED": "0"},
        cwd=Path(__file__).resolve().parents[1],
        check=True,
    )


_POLICY = """
use expiration
caveat enabled(ok bool) { ok }
definition shapes/person {}
definition shapes/group { relation member: shapes/person }
definition spec/folder {
    relation member: shapes/person // rebac:const=alice
}
definition spec/doc {
    relation direct: shapes/person
    relation everyone: shapes/person:*
    relation fixed: shapes/person:alice
    relation conditional: shapes/person | shapes/person with enabled
    relation temporary: shapes/person with expiration
    relation team: shapes/group#member
    relation link: shapes/group
    relation backed: spec/folder#member
    relation malformed: shapes/person
}
definition spec/codedfolder { relation direct: shapes/person }
"""


@pytest.fixture
def stored(transactional_db):
    from rebac import system_context
    from rebac.models import active_relationship_model
    from rebac.schema import parse_zed
    from spec.app.models import CodedFolder, Doc, Folder
    from spec.security import security_world

    schema = parse_zed(_POLICY)
    with security_world(schema):
        with system_context(reason="stored membership fixture"):
            Doc.objects.bulk_create([Doc(pk=1), Doc(pk=2, parent_id=1), Doc(pk=3, parent_id=2)])
            Folder.objects.create(pk=1)
            CodedFolder.objects.bulk_create(
                [
                    CodedFolder(pk=1, code=None),
                    CodedFolder(pk=2, code="a"),
                    CodedFolder(pk=3, code="b"),
                ]
            )

        def fact(pk, relation, subject="shapes/person:alice", resource="spec/doc", **options):
            # Include pre-validation storage: a rejected suffix, a wildcard
            # on a concrete shape and a wire identity that cannot be converted.
            kind, wire = subject.split(":")
            identity, _, suffix = wire.partition("#")
            active_relationship_model().objects.create(
                resource_type=resource,
                resource_id=str(pk),
                relation=relation,
                subject_type=kind,
                subject_id=identity,
                optional_subject_relation=suffix,
                **options,
            )

        fact(1, "direct")
        fact(2, "direct", "shapes/person:bob")
        fact(3, "direct", "shapes/person:*")
        fact(2, "everyone", "shapes/person:*")
        fact(1, "everyone")
        fact(1, "fixed")
        fact(2, "fixed", "shapes/person:bob")
        fact(1, "conditional", caveat_name="enabled")
        fact(2, "conditional")
        fact(1, "temporary", expires_at=datetime(2025, 1, 1, tzinfo=UTC))
        fact(2, "temporary", expires_at=datetime(2027, 1, 1, tzinfo=UTC))
        fact(3, "temporary")
        fact("g", "member", resource="shapes/group")
        fact(1, "team", "shapes/group:g#member")
        fact(2, "team", "shapes/group:g")
        fact(3, "team", "shapes/group:h#member")
        fact(1, "link", "shapes/group:g")
        fact(2, "link", "shapes/group:h")
        fact(3, "backed", "spec/folder:1#member")
        fact("01", "malformed")
        fact(2, "malformed")
        fact(1, "direct", resource="spec/codedfolder")
        fact(2, "direct", resource="spec/codedfolder")
        yield schema


def _compare(
    schema,
    name,
    expected,
    *,
    at=None,
    actor="alice",
    target=None,
    profile=None,
    negated=False,
    even=False,
    converging=False,
    upper=False,
):
    from rebac import SubjectRef
    from rebac.compile.predicate import At, Bound, Compiler, is_false
    from rebac.schema.ast import member
    from spec.app.models import CodedFolder, Doc

    if at is None:
        at = At("spec/doc", F("pk"), Doc._meta.pk, True, candidates=True)
    model = Doc if at.resource_type == "spec/doc" else CodedFolder
    definition = schema.get_definition(at.resource_type)
    relation = member(definition, name)
    bound = Bound.UPPER if upper else Bound.LOWER
    for inline in (False, True):
        compiler = Compiler(
            schema,
            SubjectRef.of("shapes/person", actor),
            "default",
            now=Value(datetime(2026, 1, 1, tzinfo=UTC)),
            profile=profile,
            even_exclusion_facts=even,
        )
        compiler._negated = int(negated)
        compiler._converging = int(converging)
        if inline:

            def follow(key, subject, compiler=compiler):
                # Supply just the single target of this fixture. A backed
                # constant is already terminal in the existing compiler.
                assert subject == At(key[0], F("subject_id"), None, False)
                assert key[1] == "member"
                if key[0] == "spec/folder":
                    return compiler._holds(key, subject, bound, {}, depth_possible=False)
                assert key[0] == "shapes/group"
                group = schema.get_definition(key[0])
                child = compiler._stored_shape(
                    group,
                    member(group, key[1]),
                    subject,
                    bound,
                    None,
                    lambda *_: pytest.fail("unexpected second hop"),
                )
                return compiler._inline_membership(child)

            shape = compiler._stored_shape(definition, relation, at, bound, target, follow)
            condition = compiler._inline_membership(shape)
            assert not compiler._id_sets
        else:
            condition = compiler._stored_relation(
                definition, relation, at, bound, {}, target, False
            )
            if not is_false(condition):
                assert compiler._id_sets

        for predicate, wanted in ((condition, expected), (~condition, {1, 2, 3} - expected)):
            rows = compiler.statement(
                model._base_manager.filter(predicate).values_list("pk", flat=True)
            )
            sql, params = rows.query.sql_with_params()
            if inline:
                assert "WITH " not in sql.upper()
                assert not compiler._id_sets
                if name == "direct" and at.resource_type == "spec/doc" and expected:
                    assert actor in params and actor not in sql
            assert set(rows) == wanted, (name, inline, predicate.negated)


@pytest.mark.contract(
    "SEM.direct-relation",
    "SEM.wildcard-concrete",
    "SEM.caveat-alternatives",
    "SEM.expiration-future",
    "SEM.subject-set",
    "SEM.arrow-stored",
)
def test_stored_subjects_and_liveness(stored):
    _compare(stored, "direct", {1})
    _compare(stored, "direct", {2}, actor="bob")
    _compare(stored, "everyone", {2})
    _compare(stored, "fixed", {1})
    _compare(stored, "fixed", set(), actor="bob")
    _compare(stored, "conditional", {2})
    _compare(stored, "conditional", {1, 2}, upper=True)
    _compare(stored, "temporary", {2, 3})
    _compare(stored, "team", {1})
    _compare(stored, "link", {1}, target="member")


@pytest.mark.contract("COST.component-profile-pruning", "SEM.subject-set", "SEM.arrow-stored")
def test_profile_absence_and_exceptions(stored):
    from rebac.compile.predicate import PROFILE_ANY

    # A deliberately incomplete profile makes the effect of pruning observable.
    absent = frozenset()
    _compare(stored, "direct", set(), profile=absent)
    _compare(stored, "direct", set(), profile=absent, upper=True)
    _compare(stored, "team", set(), profile=absent)
    for resource in ("spec/doc", PROFILE_ANY):
        _compare(stored, "direct", {1}, profile=frozenset({(resource, "direct")}))
    _compare(stored, "everyone", {2}, profile=absent)
    _compare(stored, "backed", {3}, profile=absent)
    _compare(stored, "link", {1}, target="member", profile=frozenset({("shapes/group", "member")}))
    _compare(stored, "direct", {1}, profile=absent, negated=True)
    _compare(stored, "direct", set(), profile=absent, negated=True, even=True)
    _compare(stored, "direct", {1}, profile=absent, negated=True, even=True, upper=True)
    _compare(stored, "direct", {1}, profile=absent, negated=True, even=True, converging=True)


@pytest.mark.contract("COST.caches-bounded")
def test_small_constants_share_the_byte_budget(stored):
    from rebac import SubjectRef, backend
    from rebac.compile import read
    from rebac.testing import count_scopes

    op = read._Operation.begin(backend(), SubjectRef.of("shapes/person", "alice"), "default")
    verdicts = op.verdicts(("spec/doc", "direct"))
    with count_scopes() as counts:
        assert op.statement(("constant", 0), verdicts, lambda: False) is False
        cost = counts.statements["bytes"]
        for index in range(1, 600):
            assert op.statement(("constant", index), verdicts, lambda: False) is False
        assert op.statement(("constant", 0), verdicts, lambda: pytest.fail("rebuilt")) is False
    assert cost > 0
    assert counts.statements == {
        "builds": 600,
        "hits": 1,
        "evictions": 0,
        "oversized": 0,
        "entries": 600,
        "bytes": 600 * cost,
    }


@pytest.mark.contract(
    "IDENT.non-canonical-wire-id",
    "IDENT.model-identities",
    "COST.converted-id-set",
    "COST.pg-wire-id-once",
)
@pytest.mark.parametrize("column", [True, False], ids=["column", "expression"])
def test_two_valued_membership(stored, column):
    from rebac.compile.predicate import At
    from spec.app.models import CodedFolder, Doc

    # The nullable reference and the failed conversion each have a true
    # control. The non-column expression also exercises PostgreSQL's EXISTS.
    for name, field in (("direct", "parent_id"), ("malformed", "pk")):
        ref = F(field) if column else F(field) + Value(0)
        _compare(stored, name, {2}, at=At("spec/doc", ref, Doc._meta.pk, True, candidates=True))

    # A real to_field bridge projects "a" and NULL. The nonmatching "b"
    # would vanish under negation if the subquery leaked that NULL.
    code = CodedFolder._meta.get_field("code")
    _compare(
        stored, "direct", {2}, at=At("spec/codedfolder", F("code"), code, True, candidates=column)
    )
