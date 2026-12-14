"""Proposal 0030. Each path constrains its own join, below the selecting query."""

import json
import re
import sqlite3
from collections import Counter
from dataclasses import replace
from hashlib import sha256
from unittest.mock import patch

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db import connection, models, transaction
from django.db.models import Count, Exists, OuterRef
from django.test import override_settings
from django.test.utils import isolate_apps

from rebac import (
    ObjectRef,
    RebacMixin,
    RelationshipTuple,
    SubjectRef,
    app_settings,
    backend,
    evaluator_scope,
    rowscope,
    system_context,
    write_relationships,
)
from rebac.compile import read
from spec.app.models import (
    Doc,
    FieldCollection,
    FieldLink,
    Folder,
    WriteAttachment,
    WriteShelf,
    WriteTask,
)
from spec.row_keys import DOC, IDS, OTHER, USER, capture, compare, rows, sweep
from spec.row_keys import compiled_candidates as compiled_candidates
from spec.scenarios.review import edge, subject, world
from spec.security import security_world
from spec.surfaces.spicedb import SpiceDB

pytestmark = pytest.mark.django_db(transaction=True)
GROUP = "spec/fieldcollection"
LINK = "spec/fieldlink"
FOLDER = "spec/folder"
ROLES = ("viewer", "editor", "commenter", "manager")
ROSTER = "\n".join(
    f'    relation {role}: auth/user // rebac:field={{"path":"fieldlink__task__asker","filters":{{"fieldlink__confirmed":true,"fieldlink__dismissed":false,"fieldlink__role":"{role}"}}}}'
    for role in ROLES
)
POLICY = """
definition auth/user {}
definition spec/folder {
    relation viewer: auth/user
}
definition spec/fieldlink {
    relation viewer: auth/user
    relation bucket: spec/fieldcollection // rebac:field=collection
    relation related: spec/fieldcollection // rebac:field=folder__fieldlink__collection
    permission behind_key = bucket->via_path
    permission mixed = (bucket->read + related->read)
    permission reversed_mixed = (related->read + bucket->read)
}
definition spec/doc {
    relation bucket: spec/fieldcollection
    relation ancestor: spec/folder // rebac:field=folder__parent
    relation active: spec/folder // rebac:field={"path":"folder","filters":{"folder__doc__label":"active"}}
    permission forward = ancestor->viewer
    permission filtered = active->viewer
    permission behind_wire = bucket->via_path
}
definition spec/fieldcollection {
    relation links: spec/fieldlink // rebac:field=fieldlink
    relation many: spec/folder // rebac:field=folders
    relation destination: spec/folder // rebac:field=fieldlink__folder
    relation ancestor: spec/folder // rebac:field=fieldlink__folder__parent
    relation first: spec/folder // rebac:field={"path":"fieldlink__folder","filters":{"fieldlink__dismissed":false}}
    relation second: spec/folder // rebac:field={"path":"fieldlink__folder","filters":{"fieldlink__dismissed":true}}
    relation sibling: spec/folder // rebac:field={"path":"fieldlink__folder","filters":{"fieldlink__task__asker__username":"first"}}
    relation marked: spec/folder // rebac:field={"path":"fieldlink__folder","filters":{"fieldlink__data__mark":true}}
    relation missing: spec/folder // rebac:field={"path":"fieldlink__folder","filters":{"fieldlink__data__isnull":true}}
    ROSTER
    permission reverse = links->viewer
    permission through = many->viewer
    permission via_path = destination->viewer
    permission either = (first->viewer + second->viewer)
    permission both = (first->viewer & second->viewer)
    permission shared = (destination->viewer + ancestor->viewer)
    permission billed = sibling->viewer
    permission flagged = marked->viewer
    permission unmarked = missing->viewer
    permission read = (((viewer + editor) + commenter) + manager)
}
""".replace("ROSTER", ROSTER)

# Literal projections, independent of the ORM paths and filters.
GRANTS = (
    "spec/folder:1#viewer@auth/user:1",
    "spec/folder:2#viewer@auth/user:2",
    "spec/folder:3#viewer@auth/user:1",
    "spec/fieldlink:1#viewer@auth/user:1",
    "spec/fieldlink:2#viewer@auth/user:2",
    "spec/doc:1#bucket@spec/fieldcollection:1",
    "spec/doc:2#bucket@spec/fieldcollection:2",
    "spec/doc:3#bucket@spec/fieldcollection:3",
    "spec/doc:4#bucket@spec/fieldcollection:99",
)
LINKS = ((1, 1), (1, 2), (2, 1), (2, 3), (3, 2), (4, 4))
PROJECTED = [
    *(edge(f"{GROUP}:{g}#links@{LINK}:{i}") for i, (g, _) in enumerate(LINKS, 1)),
    *(edge(f"{LINK}:{i}#bucket@{GROUP}:{g}") for i, (g, _) in enumerate(LINKS, 1)),
    *(
        edge(f"{LINK}:{i}#related@{GROUP}:{g}")
        for i, groups in enumerate(((1, 2), (1, 3), (1, 2), (2,), (1, 3), (4,)), 1)
        for g in groups
    ),
    *(
        edge(f"{GROUP}:{g}#{name}@{FOLDER}:{f}")
        for name, pairs in {
            "many": LINKS,
            "destination": LINKS,
            "first": [(1, 1), (2, 1), (3, 2), (4, 4)],
            "second": [(1, 2), (2, 3)],
            "ancestor": [(1, 1), (2, 2), (3, 1)],
            "sibling": [(1, 1), (2, 3), (4, 4)],
            "marked": [(1, 1)],
            "missing": LINKS[1:],
        }.items()
        for g, f in pairs
    ),
    *(
        edge(f"{GROUP}:{i}#{role}@auth/user:{u}")
        for i, (role, u) in enumerate(zip(ROLES, (1, 2, 2, 1), strict=True), 1)
    ),
    edge(f"{DOC}:2#ancestor@{FOLDER}:1"),
    edge(f"{DOC}:3#ancestor@{FOLDER}:2"),
    edge(f"{DOC}:1#active@{FOLDER}:1"),
    edge(f"{DOC}:2#active@{FOLDER}:2"),
]

# The target grant occurs once in the listing even when two paths ask for it.
GRANT = f"{FOLDER}#viewer"
PATH = f"{GROUP}#destination->viewer"
FORMS = {
    "reverse": (FieldCollection, [f"{GROUP}#links->viewer", f"{LINK}#viewer"]),
    "forward": (Doc, [f"{DOC}#ancestor->viewer", GRANT]),
    "through": (FieldCollection, [f"{GROUP}#many->viewer", GRANT]),
    "via_path": (FieldCollection, [PATH, GRANT]),
    "filtered": (Doc, [f"{DOC}#active->viewer", GRANT]),
    "behind_key": (FieldLink, [f"{LINK}#bucket->via_path", PATH, GRANT]),
    "behind_wire": (Doc, [f"{DOC}#bucket->via_path", PATH, GRANT]),
    "read": (FieldCollection, [f"{GROUP}#{role}" for role in ROLES]),
    "shared": (FieldCollection, [PATH, f"{GROUP}#ancestor->viewer", GRANT]),
    "billed": (FieldCollection, [f"{GROUP}#sibling->viewer", GRANT]),
    "flagged": (FieldCollection, [f"{GROUP}#marked->viewer", GRANT]),
    "unmarked": (FieldCollection, [f"{GROUP}#missing->viewer", GRANT]),
    **{
        action: (
            FieldLink,
            [f"{LINK}#bucket->read", f"{LINK}#related->read", *(f"{GROUP}#{r}" for r in ROLES)],
        )
        for action in ("mixed", "reversed_mixed")
    },
    **{
        action: (FieldCollection, [f"{GROUP}#first->viewer", f"{GROUP}#second->viewer", GRANT])
        for action in ("either", "both")
    },
}


@pytest.fixture
def paths():
    with security_world(POLICY):
        with system_context(reason="one row per path intersection"):
            for i, username in enumerate(("first", "other"), 1):
                get_user_model().objects.create(pk=i, username=username)
                WriteTask.objects.create(pk=i, asker_id=i)
            for i, parent in enumerate((None, 1, 2, None), 1):
                Folder.objects.create(pk=i, parent_id=parent)
                FieldCollection.objects.create(pk=i)
                Doc.objects.create(
                    pk=i, folder_id=i if i < 4 else None, label="active" if i < 3 else ""
                )
            FieldLink.objects.bulk_create(
                [
                    FieldLink(pk=1, collection_id=1, folder_id=1, task_id=1, data={"mark": True}),
                    FieldLink(pk=2, collection_id=1, folder_id=2, task_id=2, dismissed=True),
                    FieldLink(pk=3, collection_id=2, folder_id=1, task_id=2, role="editor"),
                    FieldLink(pk=4, collection_id=2, folder_id=3, task_id=1, dismissed=True),
                    FieldLink(pk=5, collection_id=3, folder_id=2, task_id=2, role="commenter"),
                    FieldLink(pk=6, collection_id=4, folder_id=4, task_id=1, role="manager"),
                ]
            )
        write_relationships(
            RelationshipTuple(
                ObjectRef(f.type, f.id), f.relation, SubjectRef.of(f.subject.type, f.subject.id)
            )
            for f in map(edge, GRANTS)
        )
        yield


@pytest.fixture
def oracle(oracle_channel):
    service = SpiceDB(oracle_channel)
    service.materialize(world(POLICY, list(map(edge, GRANTS)), projected=PROJECTED))
    return service


def check_readers(oracle, action):
    model = FORMS[action][0]
    resource = model._meta.rebac_resource_type
    candidates = (*IDS, "5", "6") if model is FieldLink else IDS
    with evaluator_scope():
        for actor in (USER, OTHER, USER, OTHER):
            expected = {
                i for i in candidates if oracle.check(subject(str(actor)), action, resource, i)
            }
            ids = set(map(int, expected))
            with capture(False):
                control = sweep(actor, action, model=model, ids=candidates)
            with capture() as (counts, _):
                result = sweep(actor, action, model=model, ids=candidates)
            assert result == control == (Counter(ids), ids, len(ids), bool(ids), expected, expected)
            assert counts.dispatched == {
                (resource, action, "root", "lowered"): 4,
                (resource, action, "candidates", "lowered"): 2,
            }


@pytest.mark.contract("KEYS.equal-rows", "SEM.field-path", "SEM.field-null")
@pytest.mark.spicedb
@pytest.mark.parametrize(
    "action",
    [
        "reverse",
        "forward",
        "through",
        "via_path",
        "behind_key",
        "behind_wire",
        "mixed",
        "reversed_mixed",
        "filtered",
        "flagged",
        "unmarked",
    ],
)
def test_paths_cold_and_warm(paths, oracle, action):
    check_readers(oracle, action)


@pytest.mark.contract("KEYS.equal-rows", "SEM.field-path", "SEM.field-filters-same-row")
@pytest.mark.spicedb
def test_actor_over_reverse_path(paths, oracle):
    check_readers(oracle, "read")


@pytest.mark.contract("KEYS.equal-rows", "IDENT.non-canonical-wire-id")
def test_actor_operand_is_bound_and_canonical(paths, settings):
    # Isolate rebinding from any differences in the readers' grant profiles.
    settings.REBAC_ACTOR_PROFILES = False
    with evaluator_scope():
        statements = []
        for actor, expected in [(USER, [1, 4]), (OTHER, [2, 3])]:
            with capture() as (counts, sent):
                assert list(rows(actor, "read", FieldCollection)) == expected
            statements.append(sent[-1])
            assert not re.search(r'asker_id["`]?\s*=\s*[0-9]', sent[-1][0])
            if actor == OTHER:
                assert counts.statements["hits"] >= 1
                assert counts.statements["builds"] == 0
        assert statements[0] == statements[1]
        for actor, expected in [
            (USER, [1, 4]),
            (OTHER, [2, 3]),
            (SubjectRef.of("auth/user", "01"), []),
            (SubjectRef.of(FOLDER, "1"), []),
        ]:
            with capture(False):
                control = sweep(actor, "read", model=FieldCollection)
            with capture() as (counts, _):
                result = sweep(actor, "read", model=FieldCollection)
            assert result == control
            assert result[0] == Counter(expected)
            if not expected:
                assert counts.no_scope[GROUP, "read", "root", "empty"] == 4
                assert counts.dispatched == {(GROUP, "read", "candidates", "lowered"): 2}
                continue
            assert counts.dispatched == {
                (GROUP, "read", "root", "lowered"): 4,
                (GROUP, "read", "candidates", "lowered"): 2,
            }


@pytest.mark.contract("KEYS.equal-rows", "KEYS.structure", "SEM.field-filters-same-row")
@pytest.mark.spicedb
@pytest.mark.parametrize("action", ["either", "both"])
def test_two_arms_over_one_path(paths, oracle, action):
    check_readers(oracle, action)
    with capture() as (counts, statements):
        assert list(rows(USER, action, FieldCollection)) == ([1, 2] if action == "either" else [2])
    assert statements[-1][0].count(FieldLink._meta.db_table) == 2
    assert len(json.loads(counts.json_lines())["arms"]) == 3


@pytest.mark.contract("KEYS.structure", "KEYS.equal-rows")
@pytest.mark.spicedb
def test_two_targets_over_one_path_name_the_target_once(paths, oracle):
    check_readers(oracle, "shared")
    with capture() as (_, statements):
        list(rows(USER, "shared", FieldCollection))
    sql = statements[-1][0]
    assert len(re.findall(r'\bFROM ["`]spec_app_folder["`]', sql)) == 1
    assert len(re.findall(r'\bFROM ["`]rebac_ids_', sql)) == 2


@pytest.mark.contract("KEYS.equal-rows", "SEM.field-filters-same-row")
@pytest.mark.spicedb
def test_filter_on_a_sibling_of_the_target(paths, oracle):
    check_readers(oracle, "billed")


@pytest.fixture
def siblings(settings):
    """Both children have item_ptr_id. Only Task owns the parent lookup."""
    settings.REBAC_ACTOR_PROFILES = False
    with isolate_apps("spec.app"):

        class Item(RebacMixin):
            code = models.BigIntegerField(unique=True)
            linked = models.ForeignKey(
                "self", to_field="code", null=True, on_delete=models.DO_NOTHING, related_name="+"
            )

            class Meta:
                app_label = "spec_app"
                rebac_resource_type = "spec/item"

        class Task(Item):
            class Meta:
                app_label = "spec_app"
                rebac_resource_type = "spec/task"

        class Comment(Item):
            assigned = models.ForeignKey(
                Task, null=True, on_delete=models.DO_NOTHING, related_name="+"
            )
            related = models.ForeignKey(Item, on_delete=models.DO_NOTHING, related_name="+")

            class Meta:
                app_label = "spec_app"
                rebac_resource_type = "spec/comment"

    policy = """
        definition auth/user {}
        definition spec/role { relation member: auth/user }
        definition spec/item {
            relation admin: spec/role // rebac:const=admin
            relation viewer: auth/user
            relation editor: auth/user
            relation chosen: auth/user // rebac:const={"target_id":"1","filters":{"code":20}}
            permission view = (admin->member + viewer)
            permission edit = (admin->member + editor)
            permission limited = (chosen - viewer)
        }
        definition spec/task {
            relation item: spec/item // rebac:field=item_ptr
            permission view = item->view
        }
        definition spec/comment {
            relation task: spec/task // rebac:field=assigned
            relation path: spec/item // rebac:field=related__linked
            relation direct: spec/item // rebac:field=related
            permission view = (task->view + path->view)
            permission via_task = task->view
            permission shared = (direct->view + path->edit)
            permission joined_first = (path->limited + direct->limited)
            permission direct_first = (direct->limited + path->limited)
        }
    """
    # Expose the isolated tables to model discovery only for this policy.
    tables = (Item, Task, Comment)
    with connection.schema_editor() as editor:
        for model in tables:
            editor.create_model(model)
    try:
        with (
            patch.object(apps, "get_models", return_value=[*apps.get_models(), *tables]),
            security_world(policy),
        ):
            with system_context(reason="distinct child, parent and alternate keys"):
                task = Task.objects.create(id=1, code=10)
                Item.objects.create(id=2, code=20)
                Item.objects.create(id=3, code=30, linked_id=20)
                Item.objects.create(id=4, code=40)
                Comment.objects.create(id=11, code=110, assigned=task, related_id=2)
                Comment.objects.create(id=12, code=120, related_id=3)
                Comment.objects.create(id=13, code=130, related_id=4)
            write_relationships(
                [RelationshipTuple(ObjectRef("spec/role", "admin"), "member", USER)]
            )
            with evaluator_scope():
                yield Task, Comment
    finally:
        with connection.schema_editor() as editor:
            for model in reversed(tables):
                editor.delete_model(model)


@pytest.mark.contract(
    "KEYS.equal-rows", "KEYS.origin", "KEYS.pinned-choices", "KEYS.size-record", "SEM.field-path"
)
def test_sibling_parent_column_stays_on_task(siblings):
    _, comment = siblings
    # The first comment has a task, the second only a joined path. The
    # third has neither, but its own item_ptr would satisfy the witness.
    answers = []
    for mode in (False, "keys"):
        with capture(mode) as (counts, _):
            selection = rows(USER, "view", comment)
            answers.append(
                (
                    list(selection.all()),
                    backend().held(
                        subject=USER,
                        action="view",
                        resource_type="spec/comment",
                        ids=("11", "12", "13"),
                    ),
                    list(selection.scoped()),
                )
            )
    assert answers[1] == answers[0] == ([11, 12], {"11", "12"}, [11, 12])
    assert counts.dispatched == {
        ("spec/comment", "view", origin, "lowered"): 1
        for origin in ("root", "candidates", "embedded")
    }
    for event in map(json.loads, counts.json_lines().splitlines()):
        assert {"kind": "spec/item#view", "label": "kept:witness"} in event["arms"]
        if connection.vendor == "sqlite" and event["origin"] == "root":
            # Force a fresh prepare at the bound including the task membership.
            category = sqlite3.SQLITE_LIMIT_EXPR_DEPTH
            raw = connection.connection
            original = raw.setlimit(category, event["size"]["description"]["height"])
            try:
                with capture() as (bounded, _):
                    assert list(selection.order_by("-pk")) == [12, 11]
                assert bounded.dispatched == {("spec/comment", "view", "root", "lowered"): 1}
            finally:
                raw.setlimit(category, original)


@pytest.mark.contract("KEYS.equal-rows", "KEYS.grants-in-statement", "KEYS.pinned-choices")
def test_deferred_fk_requires_task_row(siblings):
    if connection.vendor not in ("sqlite", "postgresql"):
        pytest.skip("requires a deferred foreign key")
    task, comment = siblings
    with capture():
        assert list(rows(USER, "via_task", comment)) == [11]
    with transaction.atomic():
        with system_context(reason="leave the deferred reference intact"):
            task.objects.get(pk=1).delete(keep_parents=True)
        assert not task._base_manager.filter(pk=1).exists()
        assert comment._base_manager.get(pk=11).assigned_id == 1
        with capture(False):
            control = list(rows(USER, "via_task", comment))
        with capture() as (counts, _):
            assert list(rows(USER, "via_task", comment)) == control == []
        assert counts.dispatched == {("spec/comment", "via_task", "root", "lowered"): 1}
        assert {"kind": "spec/item#view", "label": "kept:witness"} in json.loads(
            counts.json_lines()
        )["arms"]
        transaction.set_rollback(True)
    assert task._base_manager.filter(pk=1).exists()


@pytest.mark.contract("KEYS.equal-rows", "KEYS.delegated-target", "SEM.field-path")
@pytest.mark.parametrize("action", ["joined_first", "direct_first"])
@pytest.mark.parametrize("project_code", [False, True])
def test_joined_to_field_and_plain_key(siblings, action, project_code, monkeypatch):
    _, comment = siblings
    with capture(False):
        control = list(rows(USER, action, comment))
    if project_code:
        # Normally both paths project pk, even though linked stores code.
        # Also exercise two distinct projections of the very same target.
        resolve = rowscope.resolve_field_backing

        def project(definition, relation):
            fields = resolve(definition, relation)
            if relation.name == "path":
                return (replace(fields[0], target_id_attr="code"),)
            return fields

        monkeypatch.setattr(rowscope, "resolve_field_backing", project)
    with capture() as (counts, _):
        assert list(rows(USER, action, comment)) == control == [11, 12]
    assert counts.dispatched == {("spec/comment", action, "root", "lowered"): 1}
    event = json.loads(counts.json_lines())
    assert {arm["kind"] for arm in event["arms"] if arm["label"] == "kept:delegated"} == {
        "spec/comment#direct->limited",
        "spec/comment#path->limited",
    }
    assert event["size"]["description"]["delegated_definitions"] == (2 if project_code else 1)


@pytest.mark.contract("KEYS.structure", "KEYS.pinned-choices")
def test_shared_witness_keeps_both_labels(siblings):
    _, comment = siblings
    with capture() as (counts, _):
        for _ in range(2):
            assert list(rows(USER, "shared", comment)) == [11, 12, 13]
    assert counts.dispatched == {("spec/comment", "shared", "root", "lowered"): 2}
    for event in map(json.loads, counts.json_lines().splitlines()):
        assert sorted(a["kind"] for a in event["arms"] if a["label"] == "kept:witness") == [
            "spec/item#edit",
            "spec/item#view",
        ]


@pytest.mark.contract("KEYS.grants-in-statement")
@pytest.mark.parametrize("change", ["remove", "flip", "revoke"])
def test_path_reads_its_facts_in_the_statement(paths, change):
    with capture(), evaluator_scope():
        prepared = rows(USER, "flagged", FieldCollection).scoped()
        assert list(prepared.all()) == [1]
        with system_context(reason="change the source or the target after preparation"):
            if change == "remove":
                FieldLink.objects.filter(pk=1).delete()
            elif change == "flip":
                FieldLink.objects.filter(pk=1).update(data={"mark": False})
            else:
                backend().delete_relationship(
                    RelationshipTuple(ObjectRef(FOLDER, "1"), "viewer", USER)
                )
        assert list(prepared.all()) == []


@pytest.mark.contract("KEYS.structure", "KEYS.equal-rows")
@pytest.mark.parametrize("action", FORMS)
def test_path_not_larger_than_compiled(paths, action, settings):
    settings.REBAC_ACTOR_PROFILES = False
    model, arms = FORMS[action]
    with capture(False) as (_, compiled):
        control = list(rows(USER, action, model))
    with capture() as (counts, lowered):
        assert list(rows(USER, action, model)) == control
    assert counts.dispatched == {(model._meta.rebac_resource_type, action, "root", "lowered"): 1}
    [(sql, binds)] = lowered
    [(reference, reference_binds)] = compiled
    listed = json.loads(counts.json_lines())["arms"]
    # With no profile, only the stored terminal grant is unknown.
    assert Counter((a["kind"], a["label"]) for a in listed) == Counter(
        (kind, "kept:unknown" if kind in (GRANT, f"{LINK}#viewer") else "needed") for kind in arms
    )
    assert len(sql.encode()) <= len(reference.encode()), (action, listed)
    assert binds <= reference_binds
    if action in ("mixed", "reversed_mixed"):
        # One target, with four role predicates, for both the FK and the path.
        assert sql.count("asker_id") == len(ROLES)
        assert len(re.findall(r'\bFROM ["`]rebac_ids_', sql)) == 2


@pytest.mark.contract("KEYS.fallback", "KEYS.structure")
@pytest.mark.parametrize("action", ["read", "flagged", "unmarked", "shared", "behind_wire"])
def test_path_binds_are_counted_as_emitted(paths, monkeypatch, action):
    key = (FORMS[action][0]._meta.rebac_resource_type, action)
    model = FORMS[action][0]

    def run():
        return list(rows(USER, action, model))

    with capture() as (counts, sent):
        expected = run()
    assert counts.dispatched == {(*key, "root", "lowered"): 1}
    binds = sent[-1][1]
    # A shared target expands twice in the budget even when the vendor keeps its name.
    if action == "shared":
        with capture() as (_, one):
            list(rows(USER, "via_path", model))
        binds += one[-1][1] - (3 + int(not connection.features.has_native_boolean_field) + 1)
    selects, levels = {"read": (4, 1), "shared": (6, 3), "behind_wire": (4, 4)}.get(action, (3, 3))
    limits = rowscope._KEY_LIMITS[connection.vendor]
    for limit, exact in (("selects", selects), ("depth", levels), ("binds", binds)):
        with monkeypatch.context() as patcher:
            patcher.setitem(
                rowscope._KEY_LIMITS, connection.vendor, limits._replace(**{limit: exact})
            )
            with capture() as (counts, _):
                assert run() == expected
            assert counts.dispatched == {(*key, "root", "lowered"): 1}
            patcher.setitem(
                rowscope._KEY_LIMITS, connection.vendor, limits._replace(**{limit: exact - 1})
            )
            with patch.object(
                rowscope._Keys, "emit", side_effect=AssertionError("oversize emitted")
            ):
                assert compare("size", run, key=key) == expected


@pytest.mark.contract("KEYS.fallback", "KEYS.structure")
@pytest.mark.parametrize("action", ["flagged", "unmarked"])
def test_path_bind_ceiling(paths, monkeypatch, action):
    operation = read._Operation.begin(backend(), USER, "default")
    monkeypatch.setattr(type(connection.features), "max_query_params", None)
    with capture() as (_, sent):
        list(rows(USER, action, FieldCollection))
    remaining = 32766 - sent[-1][1]
    for extra, expected in ((0, ""), (1, "size")):
        reason, plan = rowscope._preflight(
            operation,
            FieldCollection,
            (GROUP, action),
            read._model_at(FieldCollection),
            alias="default",
            origin="root",
            slots=remaining + extra,
            reference=lambda: operation.compiler(operation.verdicts((GROUP, action))),
            candidate_probe=False,
        )
        assert reason == expected and (plan is None) == bool(expected)


@pytest.mark.contract("KEYS.fallback")
@pytest.mark.parametrize("side", ["source", "target"])
def test_noninteger_path_identity(monkeypatch, side):
    monkeypatch.setattr(FieldCollection._meta, "rebac_id_attr", "label", raising=False)
    if side == "source":
        model, source, target, path = FieldCollection, GROUP, FOLDER, "fieldlink__folder"
    else:
        model, source, target, path = Folder, FOLDER, GROUP, "fieldlink__collection"
    with security_world(f"""
        definition auth/user {{}}
        definition {target} {{ relation viewer: auth/user }}
        definition {source} {{
            relation destination: {target} // rebac:field={path}
            permission read = destination->viewer
        }}
    """):
        compare("backing", lambda: list(rows(model=model)), key=(source, "read"))


@pytest.mark.contract("KEYS.fallback")
def test_subject_set_path_actor(paths):
    actor = SubjectRef.of(GROUP, "1", "viewer")
    compare("subject-shape", lambda: list(rows(actor, model=FieldCollection)), key=(GROUP, "read"))


@pytest.mark.contract("KEYS.embedded-reference", "KEYS.equal-rows")
def test_path_embedded_contexts(paths):
    def run():
        inner = rows(USER, "flagged", FieldCollection)
        outer = FieldCollection._base_manager.order_by("pk").values_list("pk", flat=True)
        return (
            list(outer.exclude(pk__in=inner)),
            list(outer.filter(~Exists(inner.filter(pk=OuterRef("pk"))))),
            list(
                outer.annotate(
                    total=Count("pk", filter=Exists(inner.filter(pk=OuterRef("pk"))))
                ).filter(total=0)
            ),
            list(outer.exclude(pk__in=inner[:1])),
            sorted(outer.order_by().difference(inner.order_by())),
        )

    with evaluator_scope():
        with capture(False):
            expected = run()
        with capture() as (counts, _):
            assert run() == expected == ([2, 3, 4],) * 5
        assert counts.dispatched == {(GROUP, "flagged", "embedded", "lowered"): 6}


@pytest.mark.contract(
    "KEYS.fallback", "KEYS.equal-rows", "KEYS.structure", "ROUTE.one-alias-per-statement"
)
@pytest.mark.second_database
@pytest.mark.django_db(transaction=True, databases=["default", "second"])
def test_path_second_database():
    def root_size(counts, statements):
        # The first reader may have a profile query before the root statement.
        digest = json.loads(counts.json_lines().splitlines()[0])["statement"]
        return next(
            (len(sql.encode()), binds)
            for sql, binds in statements
            if sha256(sql.encode()).hexdigest() == digest
        )

    class OtherTarget:
        def db_for_read(self, model, **hints):
            return "default" if model is Folder else "second"

    with security_world(
        POLICY
        + """
        definition writes/attachment { relation viewer: auth/user }
        definition writes/shelf {
            relation items: writes/attachment // rebac:field=attachments
            permission read = items->viewer
        }
    """,
        using="second",
    ):
        default = ContentType.objects.db_manager("default").get_for_model(WriteShelf)
        types = ContentType.objects.db_manager("second")
        previous = types.get_for_model(WriteShelf)
        if previous.pk == default.pk:
            types.filter(pk=previous.pk).update(model="reserved_shelf")
            types.clear_cache()
        stored = types.get_for_model(WriteShelf)
        assert stored.pk != default.pk
        with system_context(reason="two independently numbered stores"):
            WriteShelf.objects.create(pk=1)
            WriteAttachment.objects.create(pk=1, content_type_id=stored.pk, object_id=1)
            FieldCollection.objects.create(pk=1)
            Folder.objects.create(pk=1)
            FieldLink.objects.create(pk=1, collection_id=1, folder_id=1)
        write_relationships(
            [
                RelationshipTuple(ObjectRef(target, "1"), "viewer", USER)
                for target in (FOLDER, "writes/attachment")
            ]
        )
        with evaluator_scope():
            for model, action in [(FieldCollection, "via_path"), (WriteShelf, "read")]:
                key = (model._meta.rebac_resource_type, action)
                for actor in (USER, OTHER, USER, OTHER):
                    with capture(False, "second") as (before, compiled):
                        control = sweep(actor, action, model=model)
                    with capture("keys", "second") as (counts, sent):
                        assert sweep(actor, action, model=model) == control
                    if model is FieldCollection:
                        assert control[1] == ({1} if actor == USER else set())
                    if actor == OTHER and app_settings.REBAC_ACTOR_PROFILES:
                        assert counts.no_scope[*key, "root", "empty"] == 4
                        assert counts.dispatched == {(*key, "candidates", "lowered"): 2}
                        continue
                    assert counts.dispatched == {
                        (*key, "root", "lowered"): 4,
                        (*key, "candidates", "lowered"): 2,
                    }
                    size, binds = root_size(counts, sent)
                    reference, reference_binds = root_size(before, compiled)
                    assert size <= reference
                    assert binds <= reference_binds
        with override_settings(DATABASE_ROUTERS=[OtherTarget()]):
            assert compare(
                "alias",
                lambda: list(rows(USER, "via_path", FieldCollection).using("second")),
                key=(GROUP, "via_path"),
                using="second",
            ) == [1]
