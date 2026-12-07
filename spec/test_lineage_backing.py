"""Lineage decisions through public reads and an independent stored-chain oracle."""

import random
from contextlib import nullcontext

import pytest
from django.contrib.auth import get_user_model
from django.db.models import F
from django.test import override_settings

from rebac import (
    ObjectRef,
    PermissionDenied,
    PermissionResult,
    RelationshipTuple,
    SchemaError,
    SubjectRef,
    backend,
    check_new,
    evaluator_scope,
    permission_expression,
    proposed_forward_relationships,
    sudo,
)
from rebac.models import active_relationship_model
from rebac.schema import FieldBinding, LineageBinding, relation_dependencies
from rebac.testing import install_schema
from spec.app.models import TreeLeaf, TreeNode
from spec.scenarios.data import Fact, Scenario, Subject
from spec.security import security_world
from spec.surfaces.spicedb import SpiceDB

pytestmark = pytest.mark.django_db(transaction=True)
BINDING = '{"parent":"parent","path":"path","scope":["space","zone"],"width":6}'
SCHEMA = f"""
use typechecking
definition auth/user {{}}
definition auth/group {{
 relation member: auth/user | auth/group#member
}}
definition tree/node {{
 relation parent: tree/node // rebac:field=parent
 relation lineage: tree/node // rebac:lineage={BINDING}
 relation owner: auth/user // rebac:field=owner
 relation viewer: auth/user | auth/group#member
 relation banned: auth/user
 permission base = (owner + viewer)
 permission lineal = lineage->base
 permission open = (authenticated - lineal)
 permission kept = (lineal - banned)
 permission both = (lineal & base)
 permission read = lineal
 permission write = base
 permission delete = base
 permission create = lineal
}}
definition tree/child {{
 relation node: tree/node // rebac:field=treenode_ptr
 permission read = node->read
 permission write = node->write
 permission create = authenticated
}}
definition tree/leaf {{
 relation node: tree/node // rebac:field=node
 permission read = node->lineal
}}
"""


@pytest.fixture
def policy():
    with security_world(SCHEMA):
        yield backend()


def ref(row):
    return ObjectRef("tree/node", str(row.pk))


def subject(row):
    return SubjectRef.of("auth/user", str(row.pk))


def people():
    return [get_user_model().objects.create(username=name) for name in ("alice", "bob")]


def node(pk, parent=None, *, model=TreeNode, **values):
    scope = {"space": parent.space, "zone": parent.zone} if parent else {}
    path = (parent.path if parent else "/") + f"{pk:06d}/"
    return model.objects.create(pk=pk, parent=parent, path=path, **(scope | values))


def allowed(local, actor, action="lineal"):
    return set(local.accessible(subject=actor, action=action, resource_type="tree/node"))


@pytest.mark.contract("SEM.lineage-chain", "SEM.lineage-range", "SEM.recursion-backed-path")
@pytest.mark.spicedb
@pytest.mark.parametrize("seed,depth", [(0, 4), (1, 5), (2, 6), (3, 3), (4, 7), (5, 8), (19, 19)])
def test_lineage_equals_spicedb_parent_chain(policy, oracle_channel, seed, depth):
    rng = random.Random(seed)
    with sudo(reason="lineage world"):
        alice, bob = people()
        nodes = []
        for pk in range(1, depth + 10):
            parent = nodes[-1] if pk <= depth and nodes else rng.choice([None, *nodes])
            nodes.append(
                node(
                    pk,
                    parent,
                    owner=rng.choice([None, alice, bob]),
                    **({} if parent else {"space": rng.choice([None, 1, 2])}),
                )
            )
        leaf = TreeLeaf.objects.create(node=nodes[-1])
    facts = []
    writes = []
    for row in nodes:
        if row.parent_id:
            facts.append(
                Fact("tree/node", str(row.pk), "parent", Subject("tree/node", str(row.parent_id)))
            )
        if row.owner_id:
            facts.append(
                Fact("tree/node", str(row.pk), "owner", Subject("auth/user", str(row.owner_id)))
            )
        if rng.randrange(3) == 0:
            writes.append(RelationshipTuple(ref(row), "viewer", subject(alice)))
        if rng.randrange(4) == 0:
            writes.append(RelationshipTuple(ref(row), "banned", subject(bob)))
    writes += [
        RelationshipTuple(ObjectRef("auth/group", "41"), "member", subject(bob)),
        RelationshipTuple(ref(nodes[0]), "viewer", SubjectRef.of("auth/group", "41", "member")),
    ]
    policy.write_relationships(writes)
    for write in writes:
        facts.append(
            Fact(
                write.resource.resource_type,
                write.resource.resource_id,
                write.relation,
                Subject(
                    write.subject.subject_type,
                    write.subject.subject_id,
                    write.subject.optional_relation,
                ),
            )
        )
    facts.append(Fact("tree/leaf", str(leaf.pk), "node", Subject("tree/node", str(leaf.node_id))))
    # The oracle has only ordinary stored relations and a recursive parent arrow.
    oracle_zed = """
use typechecking
definition auth/user {}
definition auth/group {
 relation member: auth/user | auth/group#member
}
definition tree/node {
 relation parent: tree/node
 relation owner: auth/user
 relation viewer: auth/user | auth/group#member
 relation banned: auth/user
 permission base = (owner + viewer)
 permission lineal = (base + parent->lineal)
 permission kept = (lineal - banned)
 permission both = (lineal & base)
}
definition tree/leaf {
 relation node: tree/node
 permission read = node->lineal
}
"""
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(Scenario((), (), tuple(facts), (), (), schema_text=oracle_zed))
    with override_settings(REBAC_DEPTH_LIMIT=2):
        for actor in (subject(alice), subject(bob), SubjectRef.of("auth/group", "41", "member")):
            wire = Subject(actor.subject_type, actor.subject_id, actor.optional_relation)
            for action in ("lineal", "kept", "both"):
                expected = oracle.resources(wire, action, "tree/node")
                assert allowed(policy, actor, action) == expected
                assert {
                    str(pk)
                    for pk in TreeNode.objects.with_actor(actor)
                    .with_action(action)
                    .values_list("pk", flat=True)
                } == expected
                assert (
                    policy.held(
                        subject=actor,
                        action=action,
                        resource_type="tree/node",
                        ids=[str(n.pk) for n in nodes],
                    )
                    == expected
                )
                projected = TreeNode._base_manager.annotate(
                    can=permission_expression(TreeNode, action, actor=actor)
                )
                assert {
                    str(pk) for pk, can in projected.values_list("pk", "can") if can
                } == expected
                for row in nodes:
                    assert policy.check_access(
                        subject=actor, action=action, resource=ref(row)
                    ).allowed == oracle.check(wire, action, "tree/node", str(row.pk))
            assert policy.has_access(
                subject=actor, action="read", resource=ObjectRef("tree/leaf", str(leaf.pk))
            ) == oracle.check(wire, "read", "tree/leaf", str(leaf.pk))
            assert not active_relationship_model().objects.filter(relation="lineage").exists()
            assert allowed(policy, actor, "open") == {str(n.pk) for n in nodes} - allowed(
                policy, actor
            )


@pytest.mark.contract("SEM.lineage-scope", "SEM.lineage-empty", "SEM.lineage-range")
@pytest.mark.parametrize("scope", [(None, None), (1, None), (None, 2), (1, 2)])
def test_canonical_boundaries_and_empty_path(policy, scope):
    with sudo(reason="lineage boundaries"):
        alice, bob = people()
        root = node(1, owner=alice, space=scope[0], zone=scope[1])
        child = node(9, root)
        sibling = node(10, root)
        outsider = node(100, owner=bob, space=scope[0], zone=scope[1])
        bare = TreeNode.objects.create(
            pk=101, parent=root, space=root.space, zone=root.zone, owner=bob
        )
    assert allowed(policy, subject(alice)) == {str(n.pk) for n in (root, child, sibling)}
    assert allowed(policy, subject(bob)) == {str(n.pk) for n in (outsider, bare)}
    assert not policy.has_access(
        subject=subject(alice), action="lineal", resource=ObjectRef("tree/node", "999999")
    )
    assert list(
        policy.lookup_subjects(resource=ref(child), action="lineal", subject_type="auth/user")
    ) == [subject(alice)]


@pytest.mark.contract("SEM.lineage-candidate")
@pytest.mark.parametrize(
    "path,space,expect",
    [
        ("", 1, True),
        ("/000001/000003/", 1, True),
        ("/000002/000003/", 1, False),
        ("", 2, False),
        (F("name"), 1, False),
    ],
)
def test_public_candidate_projection_contract(policy, path, space, expect):
    with sudo(reason="candidate world"):
        alice, _ = people()
        root = node(1, owner=alice, space=1)
        node(2, space=1)
    definition = policy.schema().get_definition("tree/node")
    relations = {relation.name: relation for relation in definition.relations}
    assert isinstance(relations["owner"].backing, FieldBinding)
    assert isinstance(relations["lineage"].backing, LineageBinding)
    assert relations["lineage"].allowed_subjects[0].type == "tree/node"
    required = relation_dependencies(policy.schema(), "tree/node", "create")
    candidate = TreeNode(pk=3, parent=root, space=space, path=path)
    overlay = proposed_forward_relationships(candidate, definition, required_relations=required)
    assert (
        check_new(
            subject=subject(alice),
            action="create",
            resource_type="tree/node",
            relationships=overlay,
        ).allowed
        is expect
    )
    condition = policy.queryset_filter(
        model=TreeNode, subject=subject(alice), action="lineal", using="default"
    )
    assert set(TreeNode._base_manager.filter(condition).values_list("pk", flat=True)) == {root.pk}


@pytest.mark.contract("SEM.lineage-candidate", "WRT.lineage-gate")
def test_create_and_tuple_and_hook_boundaries(policy, monkeypatch):
    with sudo(reason="candidate owners"):
        alice, bob = people()
        root = node(10, owner=alice)
    candidate = TreeNode(parent=root)
    candidate.with_actor(subject(alice)).save()
    assert candidate.path == ""
    with pytest.raises(PermissionDenied):
        TreeNode(parent=root).with_actor(subject(bob)).save()
    own_root = TreeNode(owner=bob).with_actor(subject(bob))
    own_root.save()
    assert policy.has_access(subject=subject(bob), action="lineal", resource=ref(own_root))
    with pytest.raises(PermissionDenied):
        TreeNode(parent_id=F("pk")).with_actor(subject(alice)).save()
    with pytest.raises(SchemaError, match="lineage"):
        policy.write_relationships(
            [RelationshipTuple(ref(root), "lineage", SubjectRef.of("tree/node", str(root.pk)))]
        )
    monkeypatch.setattr(
        TreeNode,
        "proposed_relationships",
        lambda self, using=None: {"lineage": [SubjectRef.of("tree/node", str(root.pk))]},
    )
    with pytest.raises(SchemaError, match="lineage"):
        TreeNode(parent=root).with_actor(subject(alice)).save()


@pytest.mark.contract("SEM.lineage-chain", "SEM.lineage-range", "SEM.lineage-candidate")
@pytest.mark.spicedb
@pytest.mark.parametrize("context", [None, {"level": 1}, {"level": 3}])
def test_caveated_ancestor_matches_stored_chain(policy, oracle_channel, context):
    caveat = "caveat level_ok(level int) { level > 2 }\n"
    zed = SCHEMA.replace(
        "relation viewer: auth/user | auth/group#member",
        "relation viewer: auth/user | auth/group#member | auth/user with level_ok",
    )
    install_schema(zed.replace("use typechecking", "use typechecking\n" + caveat), backend=policy)
    with sudo(reason="caveated tree"):
        root = node(1)
        child = node(2, root)
    actor = SubjectRef.of("auth/user", "7")
    policy.write_relationships(
        [RelationshipTuple(ref(root), "viewer", actor, caveat_name="level_ok")]
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(
        Scenario(
            (),
            (),
            (
                Fact("tree/node", "1", "viewer", Subject("auth/user", "7"), caveat="level_ok"),
                Fact("tree/node", "2", "parent", Subject("tree/node", "1")),
            ),
            (),
            (),
            schema_text="use typechecking\n"
            + caveat
            + """
definition auth/user {}
definition tree/node {
 relation viewer: auth/user | auth/user with level_ok
 relation parent: tree/node
 permission read = (viewer + parent->read)
}
""",
        )
    )
    expected = oracle.decision(Subject("auth/user", "7"), "read", "tree/node", "2", context)
    result = policy.check_access(
        subject=actor, action="lineal", resource=ref(child), context=context
    )
    assert (result.result.name, result.conditional_on) == expected
    if context is None:
        assert result.result is PermissionResult.CONDITIONAL_PERMISSION
        assert result.conditional_on == ("level",)
    assert set(
        policy.accessible(
            subject=actor, action="lineal", resource_type="tree/node", context=context
        )
    ) == oracle.resources(Subject("auth/user", "7"), "read", "tree/node", context)
    assert allowed(policy, actor) == set()  # context-free enumeration is the lower bound


@pytest.mark.contract("SEM.lineage-chain", "SEM.lineage-range")
@pytest.mark.parametrize(
    "mechanism",
    [
        {"REBAC_BOUNDED_WALK": "decide"},
        {"REBAC_BOUNDED_WALK": "prove"},
        {"REBAC_ROW_SCOPE": "always"},
        {"REBAC_CHECK_ROW_SCOPE": True},
        {"REBAC_STRUCTURAL_PREFETCH": True},
    ],
)
def test_read_mechanisms_preserve_lineage(policy, mechanism):
    with sudo(reason="read mechanisms"):
        root = node(1)
        middle = node(2, root)
        child = node(3, middle)
        node(4)
    actor = SubjectRef.of("auth/user", "7")
    policy.write_relationships([RelationshipTuple(ref(root), "viewer", actor)])
    with override_settings(**mechanism, REBAC_DEPTH_LIMIT=1):
        assert allowed(policy, actor) == {"1", "2", "3"}
        assert policy.held(
            subject=actor, action="lineal", resource_type="tree/node", ids=["1", "2", "3", "4"]
        ) == {"1", "2", "3"}
        assert set(TreeNode.objects.with_actor(actor).values_list("pk", flat=True)) == {1, 2, 3}
        assert policy.has_access(subject=actor, action="lineal", resource=ref(child))


@pytest.mark.contract("SEM.lineage-chain", "WRT.lineage-update")
@pytest.mark.parametrize("scoped", [False, True])
def test_reparent_refreshes_reads_in_the_same_evaluator(policy, scoped):
    with sudo(reason="move freshness"):
        alice, bob = people()
        left = node(1, owner=alice)
        right = node(2, owner=bob)
        moved = node(3, right)
        child = node(4, moved)
    with evaluator_scope() if scoped else nullcontext():
        for parent in (left, right, left):
            from spec.test_lineage_writes import move

            with sudo(reason="complete subtree move"):
                move(TreeNode.objects, moved, parent)
            moved.refresh_from_db()
            for person, present in ((alice, parent.pk == left.pk), (bob, parent.pk == right.pk)):
                assert (
                    policy.check_access(
                        subject=subject(person), action="lineal", resource=ref(child)
                    ).allowed
                    is present
                )
                assert ({"3", "4"} <= allowed(policy, subject(person))) is present


@pytest.mark.contract("SEM.lineage-candidate")
@pytest.mark.parametrize("unresolved", ["parent_id", "space", "path", "none", "missing", "self"])
def test_candidate_self_and_unknown_values(policy, unresolved):
    with sudo(reason="candidate projection"):
        alice, bob = people()
        root = node(1, owner=alice)
        middle = node(2, root)
    candidate = TreeNode(parent=middle, owner=bob)
    if unresolved in {"parent_id", "space", "path"}:
        setattr(candidate, unresolved, F("pk"))
    elif unresolved == "missing":
        candidate.parent_id = 9999
    elif unresolved == "self":
        candidate.parent_id = None
    definition = policy.schema().get_definition("tree/node")
    if unresolved == "missing":
        with pytest.raises(ValueError, match="parent is unavailable"):
            proposed_forward_relationships(
                candidate,
                definition,
                required_relations=relation_dependencies(policy.schema(), "tree/node", "create"),
            )
        return
    overlay = proposed_forward_relationships(
        candidate,
        definition,
        required_relations=relation_dependencies(policy.schema(), "tree/node", "create"),
    )
    result = check_new(
        subject=subject(alice), action="create", resource_type="tree/node", relationships=overlay
    )
    assert result.allowed is (unresolved == "none")
    if unresolved in {"parent_id", "space", "path"}:
        assert overlay["lineage"] is None
    if unresolved == "self":
        assert overlay["lineage"] == ()
        assert check_new(
            subject=subject(bob), action="create", resource_type="tree/node", relationships=overlay
        ).allowed


@pytest.mark.contract("SEM.lineage-scope", "SEM.lineage-range", "SEM.lineage-empty")
@pytest.mark.parametrize("scope", [(None, None), (1, None), (None, 2), (1, 2)])
def test_same_paths_in_distinct_scopes_do_not_cross(policy, scope):
    install_schema(SCHEMA.replace(BINDING, BINDING[:-1] + ',"segment":"serial"}'))
    with sudo(reason="scope separation"):
        alice, bob = people()
        root = TreeNode.objects.create(
            pk=1, serial=1, path="/000001/", space=scope[0], zone=scope[1], owner=alice
        )
        TreeNode.objects.create(
            pk=2,
            serial=999999,
            path=root.path + "999999/",
            parent=root,
            space=root.space,
            zone=root.zone,
        )
        for pk, other in enumerate(((99, scope[1]), (scope[0], 99)), 3):
            TreeNode.objects.create(
                pk=pk, serial=1, path=root.path, space=other[0], zone=other[1], owner=bob
            )
    assert allowed(policy, subject(alice)) == {"1", "2"}
    assert allowed(policy, subject(bob)) == {"3", "4"}


@pytest.mark.contract("SEM.lineage-range", "WRT.lineage-instance")
def test_maximum_path_length_and_zero_segment(policy):
    install_schema(
        SCHEMA.replace(BINDING, '{"path":"path","parent":"parent","width":1,"segment":"serial"}')
    )
    with sudo(reason="range ceiling"):
        root = TreeNode.objects.create(pk=1, serial=0, path="/0/")
        parent = root
        for pk in range(2, 128):
            parent = TreeNode.objects.create(
                pk=pk, serial=9, parent=parent, path=parent.path + "9/"
            )
    assert len(parent.path) == TreeNode._meta.get_field("path").max_length
    actor = SubjectRef.of("auth/user", "7")
    policy.write_relationships([RelationshipTuple(ref(root), "viewer", actor)])
    assert policy.has_access(subject=actor, action="lineal", resource=ref(parent))
    assert len(allowed(policy, actor)) == 127


@pytest.mark.contract("SEM.lineage-candidate", "WRT.lineage-instance")
def test_candidate_trio_and_save_agree_on_own_root(policy):
    with sudo(reason="candidate actors"):
        alice, bob = people()
    schema = policy.schema()
    definition = schema.get_definition("tree/node")
    candidate = TreeNode(owner=alice)
    required = relation_dependencies(schema, "tree/node", "create")
    overlay = proposed_forward_relationships(candidate, definition, required_relations=required)
    assert check_new(
        subject=subject(alice), action="create", resource_type="tree/node", relationships=overlay
    ).allowed
    assert not check_new(
        subject=subject(bob), action="create", resource_type="tree/node", relationships=overlay
    ).allowed
    candidate.with_actor(subject(alice)).save()
    assert policy.has_access(subject=subject(alice), action="lineal", resource=ref(candidate))
