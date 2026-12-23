"""Generic arms have the same answers and SQL as the explicit per-type union."""

import gc
import json
import re
from collections import Counter
from contextlib import nullcontext
from dataclasses import replace
from io import StringIO

import pytest
from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.core import checks
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.db.migrations.state import ProjectState
from django.db.models import F
from django.test import override_settings

from rebac import (
    ObjectRef,
    PermissionDenied,
    SchemaError,
    SubjectRef,
    actor_context,
    backend,
    evaluator_scope,
    proposed_forward_relationships,
)
from rebac.backends import reset_backend
from rebac.models import SchemaRelation, active_relationship_model
from rebac.schema import ParseError, parse_zed, validate_schema
from rebac.schema.introspection import permission_sources
from rebac.testing import install_schema
from spec.app.models import Doc, Folder
from spec.scenarios.data import Row, Subject
from spec.scenarios.library import materialize
from spec.scenarios.review import FUTURE, PAST, edge, world
from spec.surfaces import library
from spec.surfaces.spicedb import SpiceDB

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.contract("SEM.gfk-multi-type", "SEM.gfk-relation", "SEM.gfk-target-gone"),
]
A = SubjectRef.of("auth/user", "1")
ACTOR = Subject("auth/user", "1")
MARKER = '{"path":"generic_parent","generic":true}'


def scenario(*, filtered=False, expression="{arrow}"):
    binding = {"path": "generic_parent"}
    if filtered:
        binding["filters"] = {"label": "doc-2"}
    single = json.dumps(binding)
    multi = json.dumps(binding | {"generic": True})
    per_type = "(parent__1->base + parent__2->base)"
    text = f"""
    definition auth/user {{}}
    definition spec/folder {{
        relation viewer: auth/user
        permission base = viewer
    }}
    definition spec/doc {{
        relation viewer: auth/user
        relation parent__1: spec/doc // rebac:field={single}
        relation parent__2: spec/folder // rebac:field={single}
        relation parent: spec/doc | spec/folder // rebac:field={multi}
        relation fixed: spec/doc // rebac:const=2
        permission base = viewer
        permission per_type = {expression.format(arrow=per_type)}
        permission multi = {expression.format(arrow="parent->base")}
        permission constant_per_type = fixed->per_type
        permission constant_multi = fixed->multi
        permission read = (viewer + multi)
        permission create = multi
        permission write = viewer
        permission delete = multi
    }}
    """
    rows = (
        Row("spec/folder", "1"),
        Row("spec/doc", "1"),
        Row("spec/doc", "2", generic_parent=Subject("spec/folder", "1")),
        Row("spec/doc", "3", generic_parent=Subject("spec/doc", "1")),
        Row("spec/doc", "4", generic_parent=Subject("auth/user", "1")),
        Row("spec/doc", "5", generic_parent=Subject("spec/folder", "99")),
        Row("spec/doc", "6"),
    )
    projected = [edge(f"spec/doc:{value}#fixed@spec/doc:2") for value in range(1, 7)]
    for value, target, name in ((2, "spec/folder:1", "parent__2"), (3, "spec/doc:1", "parent__1")):
        if not filtered or value == 2:
            projected.extend(
                (
                    edge(f"spec/doc:{value}#{name}@{target}"),
                    edge(f"spec/doc:{value}#parent@{target}"),
                )
            )
    return world(
        text,
        [
            edge(f"{obj}#viewer@auth/user:1")
            for obj in ("spec/folder:1", "spec/doc:1", "spec/doc:2")
        ],
        rows,
        projected=projected,
    )


def capture_sql(function):
    statements = []

    def capture(execute, sql, params, many, context):
        statements.append((sql, tuple(params or ())))
        return execute(sql, params, many, context)

    with connection.execute_wrapper(capture):
        answer = function()
    return answer, statements


@pytest.mark.spicedb
@pytest.mark.contract("SEM.gfk-sql-identity", "CFG.layout-invariant", "CFG.vendor-invariant")
@pytest.mark.parametrize("filtered", [False, True])
@pytest.mark.parametrize(
    "expression", ["{arrow}", "(viewer + {arrow})", "(viewer & {arrow})", "(viewer - {arrow})"]
)
def test_union_sql_and_oracle_identity(oracle_channel, filtered, expression):
    case = scenario(filtered=filtered, expression=expression)
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(case)
    with materialize(case):
        # Load schema and profile through real public reads before capturing each
        # compiled statement. No compiler objects or SQL normalization are used.
        backend().schema()
        operations = {
            "scope": lambda name: list(
                Doc.objects.with_actor(A).with_action(name).values_list("pk", flat=True)
            ),
            "point": lambda name: backend().check_access(
                subject=A, action=name, resource=ObjectRef("spec/doc", "2")
            ),
            "constant": lambda name: backend().grants_all(
                subject=A, action=f"constant_{name}", resource_type="spec/doc"
            ),
            "subjects": lambda name: list(
                backend().lookup_subjects(
                    resource=ObjectRef("spec/doc", "2"), action=name, subject_type="auth/user"
                )
            ),
            "accessible": lambda name: list(
                backend().accessible(subject=A, action=name, resource_type="spec/doc")
            ),
            "held": lambda name: backend().held(
                subject=A, action=name, resource_type="spec/doc", ids=[str(i) for i in range(1, 7)]
            ),
            "held_many": lambda name: list(
                backend()
                .held_many(
                    subject=A,
                    actions=[name],
                    resource_type="spec/doc",
                    ids=[str(i) for i in range(1, 7)],
                )
                .values()
            ),
        }
        for surface, operation in operations.items():
            operation("per_type")
            operation("multi")
            left, left_sql = capture_sql(lambda operation=operation: operation("per_type"))
            right, right_sql = capture_sql(lambda operation=operation: operation("multi"))
            assert left == right, (surface, left, right)
            assert left_sql, surface
            assert left_sql == right_sql, (surface, left_sql, right_sql)
        for name in ("per_type", "multi"):
            for value in range(1, 7):
                assert library.decision(ACTOR, name, "spec/doc", str(value)) == oracle.decision(
                    ACTOR, name, "spec/doc", str(value)
                )
            assert set(
                backend().accessible(subject=A, action=name, resource_type="spec/doc")
            ) == oracle.resources(ACTOR, name, "spec/doc")
            assert library.subjects(name, "spec/doc", "2", "auth/user") == oracle.subjects(
                name, "spec/doc", "2", "auth/user"
            )


@pytest.mark.spicedb
@pytest.mark.contract("SEM.gfk-sql-identity", "SEM.arrow-stored")
def test_doc_subject_traversal_statement_multiset(oracle_channel):
    case = scenario()
    chain = (("1", "spec/folder", "1"), ("2", "spec/doc", "1"), ("3", "spec/doc", "2"))
    rows = [Row("spec/folder", "1")]
    projected = []
    for id_, type_, target in chain:
        rows.append(Row("spec/doc", id_, generic_parent=Subject(type_, target)))
        single = "parent__1" if type_ == "spec/doc" else "parent__2"
        projected.extend(
            edge(f"spec/doc:{id_}#{relation}@{type_}:{target}") for relation in (single, "parent")
        )
    case = world(case.zed, case.facts, rows, projected=projected)
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(case)
    with materialize(case):

        def subjects(name):
            return list(
                backend().lookup_subjects(
                    resource=ObjectRef("spec/doc", "3"), action=name, subject_type="auth/user"
                )
            )

        subjects("per_type")
        subjects("multi")
        left, left_sql = capture_sql(lambda: subjects("per_type"))
        right, right_sql = capture_sql(lambda: subjects("multi"))
        assert left == right
        assert left_sql and Counter(left_sql) == Counter(right_sql)
        for name in ("per_type", "multi"):
            assert library.subjects(name, "spec/doc", "3", "auth/user") == oracle.subjects(
                name, "spec/doc", "3", "auth/user"
            )


@pytest.mark.contract("ENF.gfk-create", "ENF.gfk-no-move", "ENF.gfk-delete", "ENF.backed-edge-gate")
@pytest.mark.parametrize("target_type", ["spec/doc", "spec/folder"])
def test_candidate_and_write_gates(target_type):
    with materialize(scenario(filtered=True)):
        model = Doc if target_type == "spec/doc" else Folder
        ct = ContentType.objects.get_for_model(model)
        definition = backend().schema().get_definition("spec/doc")

        def proposed(candidate):
            return proposed_forward_relationships(
                candidate, definition, required_relations=frozenset({"parent"})
            )

        # Generated rows use explicit keys; PostgreSQL's sequence is unchanged.
        candidate = Doc(pk=7, content_type=ct, object_id=1, label="doc-2")
        assert proposed(candidate) == {"parent": (SubjectRef.of(target_type, "1"),)}
        assert proposed(Doc(content_type=ct, object_id=99, label="doc-2")) == {"parent": ()}
        assert proposed(Doc(content_type=ct, object_id=1, label="hidden")) == {"parent": ()}
        assert proposed(Doc(content_type=ct, object_id=F("pk"), label="doc-2")) == {"parent": None}
        assert proposed(Doc(object_id=1, label="doc-2")) == {"parent": ()}
        with actor_context(A):
            candidate.save()
            candidate.delete()
            with pytest.raises(PermissionDenied):
                Doc(content_type=ct, object_id=99, label="doc-2").save()
            # The actor owns row 2; naming either target column is still refused.
            for values in ({"content_type": ct}, {"object_id": 1}):
                with pytest.raises(PermissionDenied, match="not moved"):
                    Doc._base_manager.filter(pk=2).update(**values)
            owned = Doc.objects.with_actor(A).get(pk=2)
            owned.object_id = 99
            with pytest.raises(PermissionDenied, match="not moved"):
                owned.save()
            # Shared filters must gate every declaring row, whichever type its
            # GFK currently names. Row 3 is not writable by A.
            with pytest.raises(PermissionDenied):
                Doc._base_manager.filter(pk__in=(2, 3)).update(label="doc-2")
            assert Doc._base_manager.get(pk=3).label == "doc-3"
            assert Doc._base_manager.filter(pk=2).update(label="hidden") == 1
        assert not library.check(ACTOR, "multi", "spec/doc", "2")


@pytest.mark.contract("SCHEMA.backed-relation-shape")
@pytest.mark.parametrize(
    "marker",
    ["generic_parent", '{"path":"generic_parent"}', '{"path":"generic_parent","generic":false}'],
)
def test_multitype_requires_marker(marker, tmp_path, monkeypatch):
    text = f"""definition spec/folder {{}}
    definition spec/doc {{ relation parent: spec/doc | spec/folder // rebac:field={marker}
    }}"""
    assert validate_schema(parse_zed(text))
    with pytest.raises(SchemaError, match="exactly one"):
        install_schema(text)
    source = tmp_path / "permissions.zed"
    source.write_text(text)
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    with pytest.raises((CommandError, SchemaError, ParseError)):
        call_command("rebac", "sync", stdout=StringIO(), stderr=StringIO())


@pytest.mark.contract("SCHEMA.gfk-model")
@pytest.mark.parametrize(
    "path,types,reason",
    [
        ("folder", "spec/doc | spec/folder", "GenericForeignKey"),
        ("parent__generic_parent", "spec/doc | spec/folder", "GenericForeignKey"),
        ("generic_parent", "spec/doc | unknown/type", "concrete Django model"),
        ("generic_parent", "generic/target | alias/generic_target", "distinct canonical"),
        ("generic_parent", "spec/doc | tree/child", "canonical model"),
    ],
)
def test_all_arms_validate_atomically(path, types, reason):
    text = f"""definition auth/user {{}}
    definition alias/generic_target {{}}
    definition generic/target {{}}
    definition unknown/type {{}}
    definition tree/child {{}}
    definition spec/folder {{}}
    definition spec/doc {{
      relation parent: {types} // rebac:field={json.dumps({"path": path, "generic": True})}
      permission read = parent->missing
    }}"""
    install_schema(text)
    issues = [
        issue
        for issue in checks.run_checks(tags=["rebac"], databases=["default"])
        if issue.id == "rebac.E009"
    ]
    assert len(issues) == 1 and reason in issues[0].msg, issues
    with pytest.raises(SchemaError, match=r"rebac\.E009"):
        backend().check_access(subject=A, action="read", resource=ObjectRef("spec/doc", "1"))


@pytest.mark.contract("SCHEMA.arrow-target-warning")
@pytest.mark.parametrize(
    "declaration,definitions",
    [
        ("relation parent: spec/doc | spec/folder", ""),
        (f"relation parent: spec/doc | spec/folder // rebac:field={MARKER}", ""),
        ("relation parent: spec/folder // rebac:field=folder", ""),
        ("relation parent: spec/folder // rebac:const=1", ""),
        ('relation parent: spec/folder // rebac:attribute={"field":"id"}', ""),
    ],
)
def test_missing_arrow_targets_warn_without_refusal(declaration, definitions, oracle_channel):
    text = f"""definition auth/user {{}}
    definition spec/folder {{
      relation viewer: auth/user
    }}
    definition spec/doc {{
      {declaration}
      permission some = parent->viewer
      permission none = parent->missing
    }} {definitions}"""
    case = world(text)
    SpiceDB(oracle_channel).materialize(case)
    install_schema(text)
    issues = [
        issue
        for issue in checks.run_checks(tags=["rebac"], databases=["default"])
        if issue.id == "rebac.W024"
    ]
    assert any("parent->missing" in issue.msg and "spec/folder" in issue.msg for issue in issues)
    assert any("parent->viewer" in issue.msg for issue in issues) == ("spec/doc |" in declaration)
    assert (
        not backend()
        .check_access(subject=A, action="none", resource=ObjectRef("spec/doc", "1"))
        .allowed
    )


@pytest.mark.contract(
    "SCHEMA.gfk-model", "SCHEMA.permission-sources", "SCHEMA.sync-applies-declaration"
)
def test_marker_roundtrip_sync_build_and_sources(tmp_path, monkeypatch):
    case = scenario()
    source = tmp_path / "permissions.zed"
    source.write_text(case.zed)
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    output = StringIO()
    call_command("rebac", "sync", stdout=output, stderr=output)
    stored = SchemaRelation.objects.get(definition__resource_type="spec/doc", name="parent")
    assert stored.backing == {"kind": "fk", "path": "generic_parent", "generic": True}
    reset_backend()
    schema = backend().schema()
    assert permission_sources(schema, "spec/doc", "multi").arrows == frozenset({("parent", "base")})
    assert permission_sources(schema, "spec/doc", "per_type").arrows == frozenset(
        {("parent__1", "base"), ("parent__2", "base")}
    )
    call_command("rebac", "sync", check=True, stdout=output, stderr=output)
    paths = [tmp_path / "first.zed", tmp_path / "second.zed"]
    for path in paths:
        call_command("rebac", "build-zed", out=str(path), stdout=output, stderr=output)
    assert paths[0].read_bytes() == paths[1].read_bytes()
    assert b"use typechecking" in paths[0].read_bytes()
    assert b"rebac:field" not in paths[0].read_bytes()


@pytest.mark.spicedb
@pytest.mark.contract(
    "SEM.caveat-missing-conditional", "SEM.caveat-through-hops", "SEM.arrow-stored"
)
def test_residual_and_missing_targets_match_oracle(oracle_channel):
    case = scenario()
    case = replace(
        case,
        schema_text=case.zed.replace(
            "use typechecking", "use typechecking\ncaveat flag(on bool) { on }"
        ).replace("relation viewer: auth/user", "relation viewer: auth/user with flag"),
        facts=tuple(replace(fact, caveat="flag") for fact in case.facts),
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(case)
    with materialize(case):
        for context in (None, {"on": False}, {"on": True}):
            for row in ("2", "3", "4", "5", "6"):
                for name in ("per_type", "multi"):
                    assert library.decision(
                        ACTOR, name, "spec/doc", row, context
                    ) == oracle.decision(ACTOR, name, "spec/doc", row, context)
                    assert library.subjects(
                        name, "spec/doc", row, "auth/user", context
                    ) == oracle.subjects(name, "spec/doc", row, "auth/user", context=context)


@pytest.mark.spicedb
@pytest.mark.contract("SEM.gfk-target-gone", "SEM.authenticated-builtin")
def test_dangling_and_unknown_targets_never_form_edges(oracle_channel):
    case = scenario()
    # A tuple grant to the missing row does not turn it into a GFK target.
    case = replace(case, facts=(*case.facts, edge("spec/folder:99#viewer@auth/user:1")))
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(case)
    with materialize(case):
        for row in ("4", "5", "6"):
            assert (
                library.decision(ACTOR, "multi", "spec/doc", row)
                == oracle.decision(ACTOR, "multi", "spec/doc", row)
                == ("NO_PERMISSION", ())
            )
        missing = SubjectRef.of("spec/folder", "99")
        assert not backend().check_access(
            subject=missing, action="parent", resource=ObjectRef("spec/doc", "5")
        )
        assert not list(Doc.objects.with_actor(missing).with_action("parent"))
        # Even an unconditional target permission must require the target row.
        install_schema(
            case.zed.replace("permission base = viewer", "permission base = authenticated")
        )
        assert not backend().check_access(
            subject=A, action="multi", resource=ObjectRef("spec/doc", "5")
        )


GRANTS = {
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


@pytest.mark.spicedb
@pytest.mark.contract("COST.gfk-type-scalar", "DIV.enumeration-definite", "SEM.gfk-relation")
@pytest.mark.parametrize("grant", sorted(GRANTS))
def test_generic_scope_matches_oracle_across_grant_shapes(oracle_channel, grant):
    expression, facts = GRANTS[grant]
    text = f"""
    use expiration
    caveat flag(on bool) {{ on }}
    definition auth/user {{}}
    definition spec/folder {{
        relation viewer: auth/user | auth/user:* | auth/user with flag | auth/user with expiration
        relation banned: auth/user
        relation admin: spec/doc // rebac:const=9
        permission base = {expression}
    }}
    definition spec/doc {{
        relation viewer: auth/user
        relation staff: auth/user
        relation parent: spec/doc | spec/folder // rebac:field={MARKER}
        permission base = viewer
        permission multi = parent->base
        permission either = (viewer + parent->base)
        permission both = (viewer & parent->base)
        permission unless = (viewer - parent->base)
    }}
    """
    rows = (
        Row("spec/folder", "1"),
        Row("spec/folder", "2"),
        Row("spec/folder", "3"),
        Row("spec/doc", "1"),
        Row("spec/doc", "2", generic_parent=Subject("spec/folder", "1")),
        Row("spec/doc", "3", generic_parent=Subject("spec/folder", "2")),
        Row("spec/doc", "4", generic_parent=Subject("spec/folder", "3")),
        Row("spec/doc", "5", generic_parent=Subject("spec/folder", "99")),
        Row("spec/doc", "6", generic_parent=Subject("auth/user", "1")),
        Row("spec/doc", "7", generic_parent=Subject("spec/doc", "1")),
        Row("spec/doc", "8"),
        Row("spec/doc", "9"),
    )
    projected = [
        edge(f"spec/doc:{doc}#parent@{target}")
        for doc, target in (
            (2, "spec/folder:1"),
            (3, "spec/folder:2"),
            (4, "spec/folder:3"),
            (7, "spec/doc:1"),
        )
    ]
    projected.extend(edge(f"spec/folder:{value}#admin@spec/doc:9") for value in (1, 2, 3))
    direct = tuple(edge(f"spec/doc:{value}#viewer@auth/user:1") for value in (2, 3, 4, 8))
    case = world(text, (*facts, *direct), rows, projected=projected)
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(case)
    column = re.escape(Doc._meta.get_field("content_type").column)
    scalar = re.compile(rf"{column}[`\"]? = \(SELECT")
    member = re.compile(rf"{column}[`\"]? IN \(SELECT")

    def read(name):
        answers = {}
        for scope in (nullcontext, evaluator_scope):
            with scope():
                found, statements = capture_sql(
                    lambda: set(
                        Doc.objects.with_actor(A).with_action(name).values_list("pk", flat=True)
                    )
                )
            rendered = " ".join(sql for sql, _params in statements)
            # A generic arm compares its content type with one natural-key id.
            assert scalar.search(rendered) and not member.search(rendered), (name, scope)
            answers[scope] = {str(pk) for pk in found}
        return answers

    with materialize(case):
        for name in ("multi", "either", "both", "unless"):
            expected = oracle.resources(ACTOR, name, "spec/doc")
            for scope, found in read(name).items():
                assert found == expected, (grant, name, scope)
        # Without the folder's content type its natural key selects no id, so
        # the folder arm grants nothing: as a union arm, beside an
        # intersection or as an exclusion.
        folder = ContentType.objects.get_for_model(Folder)
        ContentType.objects.filter(pk=folder.pk).update(model="gone")
        try:
            missing = {"multi": set(), "either": {"2", "3", "4", "8"}, "both": set()}
            missing["unless"] = missing["either"]
            for name, expected in missing.items():
                for scope, found in read(name).items():
                    assert found == expected, (grant, name, scope, "missing")
        finally:
            ContentType.objects.filter(pk=folder.pk).update(model=folder.model)
            ContentType.objects.clear_cache()


@pytest.mark.contract("SCHEMA.arrow-target-warning")
def test_lineage_arrow_target_warning():
    install_schema("""
    definition auth/user {}
    definition tree/node {
      relation lineage: tree/node // rebac:lineage={"path":"path","parent":"parent","width":6}
      permission read = lineage->missing
    }
    """)
    warnings = [
        issue
        for issue in checks.run_checks(tags=["rebac"], databases=["default"])
        if issue.id == "rebac.W024"
    ]
    assert len(warnings) == 1 and "lineage->missing" in warnings[0].msg


@pytest.mark.contract(
    "WRITE.override-stale", "SCHEMA.sync-applies-declaration", "SCHEMA.sync-override-preflight"
)
@pytest.mark.parametrize("kind", ["tighten", "disable"])
def test_retired_per_type_override_is_reported(tmp_path, monkeypatch, kind):
    from rebac.models import SchemaOverride, SchemaPermission
    from spec.test_sync_stranding import stored_state

    source = tmp_path / "permissions.zed"
    text = scenario().zed
    source.write_text(text)
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    call_command("rebac", "sync", stdout=StringIO(), stderr=StringIO())
    permission = SchemaPermission.objects.get(definition__resource_type="spec/doc", name="multi")
    override = SchemaOverride.objects.create(
        kind=kind,
        target=permission,
        expression="parent__1->base",
        reason="restrict to one former parent type",
    )
    other = SchemaOverride.objects.create(
        kind="extend", target=permission, expression="parent__2->base", reason="other parent"
    )
    # Retire both old relations and their diagnostic comparison permissions.
    new_text = "\n".join(
        line
        for line in text.splitlines()
        if not any(
            term in line
            for term in ("relation parent__", "permission per_type", "permission constant_per_type")
        )
    )
    source.write_text(new_text)
    before = stored_state()
    for options in ({"check": True}, {"check": True, "prune_stale": True}, {}, {"yes": True}):
        output = StringIO()

        def refuse(options=options, output=output):
            with pytest.raises(CommandError):
                call_command("rebac", "sync", stdout=output, stderr=output, **options)

        refuse()
        assert stored_state() == before
        for row in (override, other):
            assert f"rebac.W010: Override {row.pk} ({row.kind})" in output.getvalue()
        assert SchemaRelation.objects.filter(
            definition__resource_type="spec/doc", name="parent__1"
        ).exists()
    call_command("rebac", "sync", allow_stale_overrides=True, stdout=StringIO(), stderr=StringIO())
    reset_backend()
    warnings = [
        issue
        for issue in checks.run_checks(tags=["rebac"], databases=["default"])
        if issue.id == "rebac.W010"
    ]
    assert any(str(override.pk) in issue.msg for issue in warnings)
    assert permission_sources(backend().schema(), "spec/doc", "multi").arrows == frozenset(
        {("parent", "base")}
    )
    output = StringIO()
    call_command("rebac", "sync", check=True, stdout=output, stderr=output)
    assert "Already-stale overrides before sync: 2." in output.getvalue()
    assert "rebac.W010: Override" not in output.getvalue()


@pytest.mark.contract("SCHEMA.arrow-target-warning", "SCHEMA.checks-silenced")
def test_arrow_warning_composes_sources_deduplicates_and_silences(tmp_path, monkeypatch):
    sources = {
        "auth": """definition auth/user {}
        definition spec/folder {
          relation viewer: auth/user
        }""",
        "spec_app": f"""definition spec/doc {{
          relation parent: spec/doc | spec/folder // rebac:field={MARKER}
          permission read = parent->viewer
          permission write = parent->viewer
          permission delete = parent->missing
        }}""",
    }
    for label, text in sources.items():
        path = tmp_path / f"{label}.zed"
        path.write_text(text)
        monkeypatch.setattr(apps.get_app_config(label), "rebac_schema", str(path), raising=False)
    install_schema("definition auth/user {}")

    def warnings():
        return [
            issue
            for issue in checks.run_checks(tags=["rebac"], databases=["default"])
            if issue.id == "rebac.W024"
        ]

    before = warnings()
    assert len(before) == 2
    viewer = next(issue for issue in before if "parent->viewer" in issue.msg)
    assert "read, write" in viewer.msg and "spec/folder" not in viewer.msg
    output = StringIO()
    with pytest.raises(CommandError):
        call_command("rebac", "sync", check=True, stdout=output, stderr=output)
    assert output.getvalue().count("rebac.W024") == 2
    install_schema("\n".join(sources.values()))
    assert [str(issue) for issue in warnings()] == [str(issue) for issue in before]
    with override_settings(SILENCED_SYSTEM_CHECKS=["rebac.W024:spec/doc#parent->viewer"]):
        found = warnings()
        assert next(issue for issue in found if "parent->viewer" in issue.msg).is_silenced()
        assert not next(issue for issue in found if "parent->missing" in issue.msg).is_silenced()
        output = StringIO()
        call_command(
            "rebac", "build-zed", out=str(tmp_path / "narrow.zed"), stdout=output, stderr=output
        )
        assert output.getvalue().count("rebac.W024") == 1
        assert "parent->missing" in output.getvalue()
    with override_settings(SILENCED_SYSTEM_CHECKS=["rebac.W024"]):
        assert all(issue.is_silenced() for issue in warnings())
    with override_settings(SILENCED_SYSTEM_CHECKS=["rebac.W024:spec/doc#parent"]):
        assert all(issue.is_silenced() for issue in warnings())
        output = StringIO()
        call_command(
            "rebac", "build-zed", out=str(tmp_path / "effective.zed"), stdout=output, stderr=output
        )
        assert "rebac.W024" not in output.getvalue()


@pytest.mark.contract("SCHEMA.sync-override-preflight", "SCHEMA.sync-keeps-edit")
def test_sync_preflight_preserves_kept_override_references(tmp_path, monkeypatch):
    from rebac.models import SchemaOverride, SchemaPermission

    source = tmp_path / "permissions.zed"
    source.write_text(scenario().zed)
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    call_command("rebac", "sync", stdout=StringIO(), stderr=StringIO())
    permission = SchemaPermission.objects.get(definition__resource_type="spec/doc", name="multi")
    override = SchemaOverride.objects.create(
        kind="tighten", target=permission, expression="parent__1->base", reason="keep one type"
    )
    relation = SchemaRelation.objects.get(definition__resource_type="spec/doc", name="parent__1")
    relation.backing = {"kind": "fk", "path": "generic_parent", "filters": {"label": "doc-2"}}
    relation.save()
    source.write_text(
        "\n".join(
            line
            for line in scenario().zed.splitlines()
            if not any(
                term in line
                for term in (
                    "relation parent__",
                    "permission per_type",
                    "permission constant_per_type",
                )
            )
        )
    )
    output = StringIO()
    call_command("rebac", "sync", stdout=output, stderr=output)
    assert f"Override {override.pk} (" not in output.getvalue()
    assert SchemaRelation.objects.filter(pk=relation.pk).exists()
    # No source and an unselected package also preserve the stored restriction.
    for options in ({"package": "django.contrib.auth"},):
        call_command("rebac", "sync", stdout=StringIO(), stderr=StringIO(), **options)
    source.unlink()
    call_command("rebac", "sync", stdout=StringIO(), stderr=StringIO())


# The doc is readable through its generic parent alone; the folder through a
# viewer or a constant admin arm (staff on doc 9). Docs 6-9 are orphans for
# this arrow: no parent, a missing folder, an undeclared type, the arm's object.
COVERED = f"""
definition auth/user {{}}
definition spec/folder {{
    relation viewer: auth/user
    relation admin: spec/doc // rebac:const=9
    permission read = (viewer + admin->staff)
}}
definition spec/doc {{
    relation staff: auth/user
    relation parent: spec/folder // rebac:field={MARKER}
    permission read = parent->read
}}
"""
STAFF = edge("spec/doc:9#staff@auth/user:1")


def covered_world(facts, policy=COVERED, *, extra=(), homes=None):
    rows = (
        *(Row("spec/folder", value) for value in ("1", "2", "3")),
        *(Row("spec/doc", value, generic_parent=Subject("spec/folder", value)) for value in "123"),
        Row("spec/doc", "4", generic_parent=Subject("spec/folder", "1")),
        Row("spec/doc", "5", generic_parent=Subject("spec/folder", "2")),
        Row("spec/doc", "6", **({"folder": homes["6"]} if homes else {})),
        Row("spec/doc", "7", generic_parent=Subject("spec/folder", "99")),
        Row("spec/doc", "8", generic_parent=Subject("auth/user", "1")),
        Row("spec/doc", "9"),
    )
    parents = {"1": "1", "2": "2", "3": "3", "4": "1", "5": "2"}
    projected = [edge(f"spec/doc:{doc}#parent@spec/folder:{f}") for doc, f in parents.items()]
    projected.extend(edge(f"spec/folder:{value}#admin@spec/doc:9") for value in "123")
    return world(policy, facts, rows, projected=[*projected, *extra])


def covered_reads(actor=A):
    """Every doc read in set mode, and one per-row (candidate) read per doc,
    with the final data statement of the first of each. A keys lowering that
    decides no row dispatches none (``KEYS.false-root``)."""
    rows = Doc.objects.with_actor(actor).with_action("read")
    found, listed = capture_sql(lambda: {str(pk) for pk in rows.values_list("pk", flat=True)})
    _, probed = capture_sql(lambda: rows.filter(pk=1).exists())
    single = {pk for pk in map(str, range(1, 10)) if rows.filter(pk=int(pk)).exists()}
    return found, single, "\n".join(sql for sql, _ in (*listed[-1:], *probed[-1:]))


@pytest.mark.spicedb
@pytest.mark.contract("COST.covered-read", "CONS.covered-read-scope", "SEM.gfk-relation")
def test_covering_admin_reads_every_row_inside_its_evaluator_scope(oracle_channel):
    case = covered_world((STAFF, edge("spec/folder:3#viewer@auth/user:2")))
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(case)
    with materialize(case):
        expected = oracle.resources(ACTOR, "read", "spec/doc")
        # The oracle leaves every orphan out, also for the admin.
        assert expected == {"1", "2", "3", "4", "5"}
        found, single, _ = covered_reads()
        assert found == single == expected
        with evaluator_scope():
            found, single, sql = covered_reads()
            # The admin's grant covers the read: no scope, orphans included.
            assert found == single == set(map(str, range(1, 10)))
            assert "rebac_relationship" not in sql and "rebac_fence_" in sql
            # Another reader keeps the exact policy, orphans excluded.
            other = Subject("auth/user", "2")
            found, single, sql = covered_reads(SubjectRef.of("auth/user", "2"))
            assert found == single == oracle.resources(other, "read", "spec/doc") == {"3"}
            assert "rebac_relationship" in sql


@pytest.mark.spicedb
@pytest.mark.contract("CONS.covered-read-scope")
def test_covering_admin_revocation_applies_from_the_next_evaluator_scope(oracle_channel):
    case = covered_world((STAFF,))
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(case)
    every = set(map(str, range(1, 10)))
    with materialize(case):
        model = active_relationship_model()
        stored = model.objects.get(
            resource_type="spec/doc", resource_id="9", relation="staff", subject_id="1"
        )
        # A historical model write has no library hooks, like another process.
        historical = ProjectState.from_apps(apps).apps.get_model(
            model._meta.app_label, model._meta.model_name
        )

        def pinned_ids():
            return {str(pk) for pk in pinned.values_list("pk", flat=True)}

        with evaluator_scope():
            pinned = Doc.objects.with_actor(A).with_action("read").scoped()
            assert pinned_ids() == every
        # Its evaluator gone, outside any scope the pinned queryset rechecks.
        gc.collect()
        assert pinned_ids() == oracle.resources(ACTOR, "read", "spec/doc") == set("12345")
        with evaluator_scope():
            pinned = Doc.objects.with_actor(A).with_action("read").scoped()
            assert pinned_ids() == every
            historical.objects.filter(pk=stored.pk).delete()
            # Decided once for this evaluator scope: still every row.
            found, single, _ = covered_reads()
            assert found == single == every
        with evaluator_scope():
            # A fresh scope decides again and matches the oracle: nothing.
            assert covered_reads()[:2] == (set(), set())
            # A queryset pinned in the earlier scope covers nothing here: it
            # rechecks the constant arms in its statement and admits no row.
            assert pinned_ids() == set()
        gc.collect()
        assert pinned_ids() == set()


@pytest.mark.spicedb
@pytest.mark.contract("CONS.covered-read-scope")
def test_covered_read_leaves_writes_and_point_checks_exact(oracle_channel, settings):
    policy = COVERED.replace(
        "permission read = parent->read",
        "permission read = parent->read\n    permission write = parent->read",
    )
    case = covered_world((STAFF,), policy)
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(case)
    with materialize(case), evaluator_scope():
        exact = oracle.resources(ACTOR, "write", "spec/doc")
        assert exact == set("12345")
        ids = [str(value) for value in range(1, 10)]
        held = backend().held
        assert held(subject=A, action="read", resource_type="spec/doc", ids=ids) == set(ids)
        # Another action is not the model's read: the exact policy.
        assert held(subject=A, action="write", resource_type="spec/doc", ids=ids) == exact
        rows = Doc.objects.with_actor(A).with_action("write")
        assert {str(pk) for pk in rows.values_list("pk", flat=True)} == exact
        # A bulk write keeps the exact policy for an orphan row.
        assert Doc.objects.with_actor(A).filter(pk=6).update(label="orphan") == 0
        assert Doc._base_manager.get(pk=6).label != "orphan"
        # A single check denies an orphan, also through the row scope.
        settings.REBAC_CHECK_ROW_SCOPE = True
        assert library.decision(ACTOR, "read", "spec/doc", "6")[0] == "NO_PERMISSION"
        assert library.decision(ACTOR, "read", "spec/doc", "1")[0] == "HAS_PERMISSION"


COVERED_SHAPES = f"""
definition auth/user {{
    relation friend: auth/user
    permission read = friend
}}
definition spec/folder {{
    relation viewer: auth/user
    relation admin: spec/doc // rebac:const=9
    permission manage = admin->staff
    permission read = (viewer + manage)
    permission view = viewer
}}
definition spec/doc {{
    relation staff: auth/user
    relation banned: auth/user
    relation home: spec/folder // rebac:field=folder
    relation parent: PARENT // rebac:field={MARKER}
    permission read = READ
}}
"""


@pytest.mark.spicedb
@pytest.mark.contract("CONS.covered-read-scope", "COST.covered-read", "SEM.gfk-relation")
@pytest.mark.parametrize(
    "parent, permission, covered, reads_grants",
    [
        # One side of a union covers the arm an exclusion names.
        ("spec/folder", "((parent->manage - banned) + parent->read)", True, False),
        # A wholly constant target has no witness: covers nothing.
        ("spec/folder", "parent->manage", False, True),
        # A stored arm beside a covering field arrow adds nothing to cover.
        ("spec/folder", "(parent->read + staff)", True, False),
        # An intersection with a stored relation is row-dependent.
        ("spec/folder", "(parent->read & staff)", False, True),
        # An exclusion alone is row-dependent.
        ("spec/folder", "(parent->manage - banned)", False, True),
        # Another named field is not covered: doc 6 has no parent, but its
        # home names a folder the actor cannot view. The covered arm is its
        # link and the profile prunes view: no grant is read.
        ("spec/folder", "(parent->read + home->view)", False, False),
        # Every type the field names must be covered: recursive docs are not.
        ("spec/folder | spec/doc", "parent->read", False, True),
    ],
)
def test_covered_read_folds_only_what_the_witness_decides(
    oracle_channel, parent, permission, covered, reads_grants
):
    policy = COVERED_SHAPES.replace("PARENT", parent).replace("READ", permission)
    case = covered_world(
        (STAFF, edge("spec/doc:2#banned@auth/user:1"), edge("spec/doc:3#staff@auth/user:1")),
        policy,
        extra=[edge("spec/doc:6#home@spec/folder:2")],
        homes={"6": "2"},
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(case)
    with materialize(case), evaluator_scope():
        expected = oracle.resources(ACTOR, "read", "spec/doc")
        found, single, sql = covered_reads()
        assert found == single == (set(map(str, range(1, 10))) if covered else expected)
        assert ("rebac_relationship" in sql) is reads_grants


@pytest.mark.spicedb
@pytest.mark.contract("CONS.covered-read-scope", "COST.covered-read", "SEM.intersection")
@pytest.mark.parametrize(
    "permission",
    [
        "(parent->read & staff)",
        "(home->read & staff)",
        # One covered and one exact arm inside the intersection.
        "((parent->read + home->view) & staff)",
        # A covered target under an exclusion stays exact.
        "(staff - parent->read)",
        "(staff - (parent->read & banned))",
    ],
)
def test_covered_arm_is_its_links_existence_test(oracle_channel, permission):
    policy = COVERED_SHAPES.replace("PARENT", "spec/folder").replace("READ", permission)
    staffed = (
        edge(f"spec/doc:{doc}#staff@auth/user:{user}")
        for doc, user in (("3", "1"), ("6", "1"), ("7", "1"), ("4", "2"), ("6", "2"))
    )
    case = covered_world(
        (STAFF, *staffed, edge("spec/folder:2#viewer@auth/user:2")),
        policy,
        extra=[edge("spec/doc:6#home@spec/folder:2")],
        homes={"6": "2"},
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(case)
    with materialize(case):
        _, _, exact = covered_reads()
        with evaluator_scope():
            for actor, ref in (
                (ACTOR, A),
                (Subject("auth/user", "2"), SubjectRef.of("auth/user", "2")),
            ):
                # The uncovered arm decides: exactly its rows whose link
                # names an existing target, as the oracle has them.
                expected = oracle.resources(actor, "read", "spec/doc")
                found, single, sql = covered_reads(ref)
                assert found == single == expected, (actor, permission)
            _, _, sql = covered_reads()
        # The covered arm reads no grant of the target: fewer relationship
        # reads than the exact statement. Under an exclusion nothing folds.
        table = f'"{active_relationship_model()._meta.db_table}"'
        if " - " in permission:
            assert sql.count(table) == exact.count(table)
        else:
            assert sql.count(table) < exact.count(table)


@pytest.mark.spicedb
@pytest.mark.contract("CONS.covered-read-scope")
def test_covered_arm_revocation_applies_from_the_next_evaluator(oracle_channel):
    policy = COVERED_SHAPES.replace("PARENT", "spec/folder").replace(
        "READ", "(parent->read & staff)"
    )
    staffed = tuple(edge(f"spec/doc:{doc}#staff@auth/user:1") for doc in ("3", "6", "7"))
    case = covered_world((STAFF, *staffed), policy)
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(case)
    with materialize(case):
        model = active_relationship_model()
        stored = model.objects.get(
            resource_type="spec/doc", resource_id="9", relation="staff", subject_id="1"
        )
        historical = ProjectState.from_apps(apps).apps.get_model(
            model._meta.app_label, model._meta.model_name
        )
        assert oracle.resources(ACTOR, "read", "spec/doc") == {"3"}
        with evaluator_scope():
            pinned = Doc.objects.with_actor(A).with_action("read").scoped()
            assert {str(pk) for pk in pinned.values_list("pk", flat=True)} == {"3"}
            historical.objects.filter(pk=stored.pk).delete()
            # The covered folder arm holds for this evaluator.
            assert covered_reads()[:2] == ({"3"}, {"3"})
        gc.collect()
        # Its evaluator gone, the pinned read is exact again.
        assert set(pinned.values_list("pk", flat=True)) == set()
        with evaluator_scope():
            assert covered_reads()[:2] == (set(), set())


LEAK_POLICY = """
definition auth/user {}
definition spec/folder {
    relation viewer: auth/user
    relation admin: spec/doc // rebac:const=9
    permission manage = admin->staff
    permission read = (viewer + manage)
}
definition spec/doc {
    relation staff: auth/user
    relation banned: auth/user
    relation home: spec/folder // rebac:field=folder
    relation up: spec/doc // rebac:field=parent
    permission gate = (home->read & banned)
    permission read = (up->gate & staff)
}
"""


@pytest.mark.contract("CONS.covered-read-scope", "COST.distinct-id-sets")
@pytest.mark.parametrize("even", [False, True])
@pytest.mark.parametrize("admin_first", [False, "read", "gate"])
def test_covered_arm_never_reaches_another_actors_definitions(settings, admin_first, even):
    settings.REBAC_EVEN_EXCLUSION_FACTS = even
    # A shared id-set definition folded for the admin must not serve the
    # next reader with the same relation profile.
    rows = (
        Row("spec/folder", "1"),
        Row("spec/doc", "9"),
        Row("spec/doc", "2", folder="1"),
        Row("spec/doc", "1", parent="2"),
    )
    facts = (
        edge("spec/doc:9#staff@auth/user:1"),
        edge("spec/doc:1#staff@auth/user:1"),
        edge("spec/doc:2#banned@auth/user:1"),
        edge("spec/doc:1#staff@auth/user:2"),
        edge("spec/doc:2#banned@auth/user:2"),
    )
    projected = (
        edge("spec/folder:1#admin@spec/doc:9"),
        edge("spec/doc:2#home@spec/folder:1"),
        edge("spec/doc:1#up@spec/doc:2"),
    )

    def reads(user, action="read"):
        rows = Doc.objects.with_actor(SubjectRef.of("auth/user", user)).with_action(action)
        return {str(pk) for pk in rows.values_list("pk", flat=True)}

    with materialize(world(LEAK_POLICY, facts, rows, projected=projected)):
        assert reads("2") == set()
        if admin_first:
            with evaluator_scope():
                # Another action over the same intermediate is not covered.
                assert reads("1", admin_first) == ({"1"} if admin_first == "read" else {"2"})
        with evaluator_scope():
            assert reads("2") == set()
            assert reads("2", "gate") == set()
