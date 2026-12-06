"""Lineage decisions through public reads and an independent stored-chain oracle."""

import random

import pytest
from django.contrib.auth import get_user_model
from django.db.models import F
from django.test import override_settings

from rebac import (
    ObjectRef, PermissionDenied, RelationshipTuple, SchemaError, SubjectRef, backend, check_new,
    permission_expression, proposed_forward_relationships, sudo,
)
from rebac.schema import FieldBinding, LineageBinding, relation_dependencies
from spec.app.models import TreeLeaf, TreeNode
from spec.scenarios.data import Fact, Scenario, Subject
from spec.security import security_world
from spec.surfaces.spicedb import SpiceDB

pytestmark = pytest.mark.django_db(transaction=True)
BINDING = '{"parent":"parent","path":"path","scope":["space","zone"],"width":6}'
SCHEMA = f"""
use typechecking
definition auth/user {{}}
definition auth/group {{ relation member: auth/user | auth/group#member }}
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
@pytest.mark.parametrize("seed,depth", [(3, 3), (19, 19)])
def test_lineage_equals_spicedb_parent_chain(policy, oracle_channel, seed, depth):
    rng = random.Random(seed)
    with sudo(reason="lineage world"):
        alice, bob = people()
        nodes = []
        for pk in range(1, depth + 10):
            parent = nodes[-1] if pk <= depth and nodes else rng.choice([None, *nodes])
            nodes.append(node(pk, parent, owner=rng.choice([None, alice, bob])))
        leaf = TreeLeaf.objects.create(node=nodes[-1])
    facts = []
    writes = []
    for row in nodes:
        if row.parent_id:
            facts.append(Fact("tree/node", str(row.pk), "parent", Subject("tree/node", str(row.parent_id))))
        if row.owner_id:
            facts.append(Fact("tree/node", str(row.pk), "owner", Subject("auth/user", str(row.owner_id))))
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
        facts.append(Fact(write.resource.resource_type, write.resource.resource_id, write.relation,
                          Subject(write.subject.subject_type, write.subject.subject_id, write.subject.optional_relation)))
    facts.append(Fact("tree/leaf", str(leaf.pk), "node", Subject("tree/node", str(leaf.node_id))))
    # The oracle has only ordinary stored relations and a recursive parent arrow.
    oracle_zed = """
use typechecking
definition auth/user {}
definition auth/group { relation member: auth/user | auth/group#member }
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
        for person in (alice, bob):
            actor = subject(person)
            wire = Subject("auth/user", str(person.pk))
            for action in ("lineal", "kept", "both"):
                expected = oracle.resources(wire, action, "tree/node")
                assert allowed(policy, actor, action) == expected
                assert {str(pk) for pk in TreeNode.objects.with_actor(actor).with_action(action).values_list("pk", flat=True)} == expected
                assert policy.held(subject=actor, action=action, resource_type="tree/node", ids=[str(n.pk) for n in nodes]) == expected
                projected = TreeNode._base_manager.annotate(can=permission_expression(TreeNode, action, actor=actor))
                assert {str(pk) for pk, can in projected.values_list("pk", "can") if can} == expected
                for row in nodes:
                    assert policy.check_access(subject=actor, action=action, resource=ref(row)).allowed == oracle.check(wire, action, "tree/node", str(row.pk))
            assert policy.has_access(subject=actor, action="read", resource=ObjectRef("tree/leaf", str(leaf.pk))) == oracle.check(wire, "read", "tree/leaf", str(leaf.pk))
            assert allowed(policy, actor, "open") == {str(n.pk) for n in nodes} - allowed(policy, actor)


@pytest.mark.contract("SEM.lineage-scope", "SEM.lineage-empty", "SEM.lineage-range")
@pytest.mark.parametrize("scope", [(None, None), (1, None), (None, 2), (1, 2)])
def test_canonical_boundaries_and_empty_path(policy, scope):
    with sudo(reason="lineage boundaries"):
        alice, bob = people()
        root = node(1, owner=alice, space=scope[0], zone=scope[1])
        child = node(9, root)
        sibling = node(10, root)
        outsider = node(100, owner=bob, space=scope[0], zone=scope[1])
        bare = TreeNode.objects.create(pk=101, parent=root, space=root.space, zone=root.zone, owner=bob)
    assert allowed(policy, subject(alice)) == {str(n.pk) for n in (root, child, sibling)}
    assert allowed(policy, subject(bob)) == {str(n.pk) for n in (outsider, bare)}
    assert not policy.has_access(subject=subject(alice), action="lineal", resource=ObjectRef("tree/node", "999999"))
    assert list(policy.lookup_subjects(resource=ref(child), action="lineal", subject_type="auth/user")) == [subject(alice)]


@pytest.mark.contract("SEM.lineage-candidate")
@pytest.mark.parametrize("path,space,expect", [("", 1, True), ("/000001/000003/", 1, True), ("/000002/000003/", 1, False), ("", 2, False), (F("name"), 1, False)])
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
    assert check_new(subject=subject(alice), action="create", resource_type="tree/node", relationships=overlay).allowed is expect
    condition = policy.queryset_filter(model=TreeNode, subject=subject(alice), action="lineal", using="default")
    assert set(TreeNode._base_manager.filter(condition).values_list("pk", flat=True)) == {root.pk}


@pytest.mark.contract("SEM.lineage-candidate", "WRT.lineage-gate")
def test_create_and_tuple_and_hook_boundaries(policy, monkeypatch):
    with sudo(reason="candidate owners"):
        alice, bob = people()
        root = node(1, owner=alice)
    candidate = TreeNode(parent=root)
    candidate.with_actor(subject(alice)).save()
    assert candidate.path == ""
    with pytest.raises(PermissionDenied):
        TreeNode(parent=root).with_actor(subject(bob)).save()
    with pytest.raises(SchemaError, match="lineage"):
        policy.write_relationships([RelationshipTuple(ref(root), "lineage", SubjectRef.of("tree/node", str(root.pk)))])
    monkeypatch.setattr(TreeNode, "proposed_relationships", lambda self, using=None: {"lineage": [SubjectRef.of("tree/node", str(root.pk))]})
    with pytest.raises(SchemaError, match="lineage"):
        TreeNode(parent=root).with_actor(subject(alice)).save()
