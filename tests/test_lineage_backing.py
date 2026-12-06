"""Lineage-backed relations: a row and its ancestors, read from a maintained path.

The equality cases compare a lineage arrow (``lineage->base``) with the
recursion it replaces (``base + parent->recursive``) on generated trees whose
deepest chain has 19 levels, in every position a policy can use it: a union,
an exclusion, an exclusion of it, and an arrow from another type.
"""

from __future__ import annotations

import io
import json
import random
from dataclasses import dataclass, field

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db.models import F, Value
from django.db.models.functions import Replace
from django.test import override_settings

from rebac import (
    ObjectRef,
    PermissionDenied,
    PermissionResult,
    RelationshipTuple,
    SchemaError,
    SubjectRef,
    check_new,
    evaluator_scope,
    permission_expression,
    sudo,
)
from rebac.backends import backend as active_backend
from rebac.backends import reset_backend
from rebac.checks import check_field_backed_relations
from rebac.field_backing import proposed_forward_relationships, resolve_lineage_backing
from rebac.models import Relationship
from rebac.schema import LineageBinding, ParseError, parse_zed, render_zed, validate_schema
from rebac.schema.ast import backing_from_dict, backing_to_dict
from rebac.schema.introspection import live_backed_resource_types
from rebac.signals import BackedEdgeDenied
from rebac.testing import install_schema
from rebac.watch import watched_for

from .testapp.models import TreeChild, TreeLeaf, TreeNode, TreeProxy, TreeSpace

pytestmark = pytest.mark.django_db

LINEAGE = '{"path":"path","parent":"parent","scope":["space"]}'
SCHEMA = f"""
definition auth/user {{}}
definition auth/group {{ relation member: auth/user | auth/group#member }}
definition tree/node {{
    relation parent: tree/node // rebac:field=parent
    relation lineage: tree/node // rebac:lineage={LINEAGE}
    relation owner: auth/user // rebac:field=owner
    relation viewer: auth/user | auth/group#member
    relation banned: auth/user

    permission base = owner + viewer
    permission recursive = base + parent->recursive
    permission lineal = lineage->base
    permission recursive_open = authenticated - recursive
    permission lineal_open = authenticated - lineal
    permission recursive_kept = recursive - banned
    permission lineal_kept = lineal - banned
    permission read = lineal
    permission write = base
}}
definition tree/leaf {{
    relation node: tree/node // rebac:field=node
    permission recursive = node->recursive
    permission lineal = node->lineal
}}
"""
PAIRS = (
    ("recursive", "lineal"),
    ("recursive_open", "lineal_open"),
    ("recursive_kept", "lineal_kept"),
)
# Deep enough for the recursive form to follow every chain of the trees below.
DEPTH = 20
DEEPEST = 19
SEGMENT = 6


def path_of(parent: TreeNode | None, pk: int, *, width: int = SEGMENT) -> str:
    return (parent.path if parent is not None else "/") + f"{pk:0{width}d}/"


@pytest.fixture
def backend(db):
    reset_backend()
    result = active_backend()
    install_schema(parse_zed(SCHEMA), backend=result)
    yield result
    reset_backend()


def node_ref(node: TreeNode) -> ObjectRef:
    return ObjectRef("tree/node", str(node.pk))


def user(subject: object) -> SubjectRef:
    return SubjectRef.of("auth/user", str(getattr(subject, "pk", subject)))


def add_node(
    parent: TreeNode | None, *, space: TreeSpace | None, width: int = SEGMENT, **values: object
) -> TreeNode:
    """Insert a node and derive its path, as a hierarchy does after the insert."""
    node = TreeNode.objects.create(parent=parent, space=space, **values)
    node.path = path_of(parent, node.pk, width=width)
    node.save(update_fields=["path"])
    return node


@dataclass
class Forest:
    nodes: list[TreeNode]
    leaves: list[TreeLeaf]
    actors: list[SubjectRef]
    spaces: list[TreeSpace | None] = field(default_factory=list)


def build_forest(
    backend, seed: int, *, extra: int, depth: int = DEEPEST, width: int = SEGMENT
) -> Forest:
    """A chain of ``depth`` levels plus ``extra`` random nodes, over three scopes (one NULL)."""
    rng = random.Random(seed)
    with sudo(reason="lineage fixtures"):
        users = [get_user_model().objects.create(username=f"u{seed}-{index}") for index in range(5)]
        spaces: list[TreeSpace | None] = [TreeSpace.objects.create(name=f"s{i}") for i in (1, 2)]
        spaces.append(None)
        nodes: list[TreeNode] = []
        levels: dict[int, int] = {}
        parent = None
        for level in range(depth):
            parent = add_node(parent, space=spaces[0], name=f"chain{level}", width=width)
            nodes.append(parent)
            levels[parent.pk] = level + 1
        for index in range(extra):
            above = rng.choice([None, *nodes])
            if above is not None and levels[above.pk] >= depth:
                above = None
            space = rng.choice(spaces) if above is None else above.space
            owner = rng.choice(users) if rng.random() < 0.2 else None
            node = add_node(above, space=space, name=f"n{index}", owner=owner, width=width)
            nodes.append(node)
            levels[node.pk] = 1 if above is None else levels[above.pk] + 1
        leaves = [
            TreeLeaf.objects.create(title=f"leaf{index}", node=rng.choice(nodes))
            for index in range(8)
        ]
    groups = [SubjectRef.of("auth/group", name, "member") for name in ("1", "2")]
    writes = [
        RelationshipTuple(ObjectRef("auth/group", "1"), "member", user(users[0])),
        RelationshipTuple(ObjectRef("auth/group", "2"), "member", groups[0]),
        RelationshipTuple(ObjectRef("auth/group", "2"), "member", user(users[1])),
    ]
    for node in nodes:
        roll = rng.random()
        if roll < 0.12:
            writes.append(RelationshipTuple(node_ref(node), "viewer", user(rng.choice(users))))
        elif roll < 0.2:
            writes.append(RelationshipTuple(node_ref(node), "viewer", rng.choice(groups)))
        if rng.random() < 0.15:
            writes.append(RelationshipTuple(node_ref(node), "banned", user(rng.choice(users))))
    # The deepest row's grant reaches nothing below it; the root's reaches the chain.
    writes.append(RelationshipTuple(node_ref(nodes[0]), "viewer", user(users[2])))
    backend.write_relationships(writes)
    actors = [user(person) for person in users] + [groups[1]]
    return Forest(nodes, leaves, actors, spaces)


def accessible(backend, actor: SubjectRef, action: str, resource_type: str) -> set[str]:
    return set(backend.accessible(subject=actor, action=action, resource_type=resource_type))


def assert_equal_forms(backend, forest: Forest, *, sample: int) -> None:
    rng = random.Random(len(forest.nodes))
    checked = rng.sample(forest.nodes, min(sample, len(forest.nodes)))
    node_ids = [str(node.pk) for node in forest.nodes]
    for actor in forest.actors:
        for recursive, lineal in PAIRS:
            expected = accessible(backend, actor, recursive, "tree/node")
            assert accessible(backend, actor, lineal, "tree/node") == expected, (actor, lineal)
            scoped = TreeNode.objects.with_actor(actor).with_action(lineal)
            assert {str(pk) for pk in scoped.values_list("pk", flat=True)} == expected
            assert (
                backend.held(subject=actor, action=lineal, resource_type="tree/node", ids=node_ids)
                == expected
            )
            for node in checked:
                assert backend.check_access(
                    subject=actor, action=lineal, resource=node_ref(node)
                ).allowed is (str(node.pk) in expected), (actor, lineal, node.path)
        assert accessible(backend, actor, "lineal", "tree/leaf") == accessible(
            backend, actor, "recursive", "tree/leaf"
        )


@override_settings(REBAC_DEPTH_LIMIT=DEPTH)
def test_lineage_equals_parent_recursion_on_a_19_level_forest(backend):
    forest = build_forest(backend, seed=19, extra=24)
    assert max(node.path.count("/") - 1 for node in forest.nodes) == DEEPEST
    assert_equal_forms(backend, forest, sample=10)
    # Nothing was written for the lineage: the path column is its only copy.
    assert not Relationship.objects.filter(relation="lineage").exists()


@pytest.mark.slow
@pytest.mark.parametrize("seed", range(6))
@override_settings(REBAC_DEPTH_LIMIT=DEPTH)
def test_lineage_equals_parent_recursion_on_random_forests(backend, seed):
    forest = build_forest(backend, seed=seed, extra=60)
    assert_equal_forms(backend, forest, sample=25)


@override_settings(REBAC_DEPTH_LIMIT=4)
def test_lineage_has_no_depth_bound(backend):
    """The recursive form stops at the depth limit; the lineage reads every ancestor."""
    forest = build_forest(backend, seed=3, extra=0)
    reader = user(get_user_model().objects.get(username="u3-2"))
    deepest = forest.nodes[-1]
    assert backend.check_access(subject=reader, action="lineal", resource=node_ref(deepest)).allowed
    assert str(deepest.pk) in accessible(backend, reader, "lineal", "tree/node")
    assert str(deepest.pk) not in accessible(backend, reader, "recursive", "tree/node")


def test_scope_and_prefix_decide_the_lineage(backend):
    with sudo(reason="lineage fixtures"):
        owner = get_user_model().objects.create(username="owner")
        first, second = TreeSpace.objects.create(name="a"), TreeSpace.objects.create(name="b")
        root = add_node(None, space=first, owner=owner)
        child = add_node(root, space=first)
        # A row whose path extends the root's but in another scope inherits nothing.
        stray = add_node(None, space=second)
        TreeNode.objects.filter(pk=stray.pk).update(path=root.path + f"{stray.pk:06d}/")
        # The segment delimiter: /000001/ is not a prefix of /0000012/.
        unpadded = add_node(None, space=first)
        TreeNode.objects.filter(pk=unpadded.pk).update(path=root.path[:-1] + "2/")
        # A row with no path yet holds only itself.
        bare = TreeNode.objects.create(space=first, parent=root, owner=owner)
        nulls = add_node(None, space=None, owner=owner)
        null_child = add_node(nulls, space=None)
    actor = user(owner)
    assert accessible(backend, actor, "lineal", "tree/node") == {
        str(node.pk) for node in (root, child, bare, nulls, null_child)
    }
    resolved = resolve_lineage_backing(
        backend.schema().get_definition("tree/node"),
        next(
            r for r in backend.schema().get_definition("tree/node").relations if r.name == "lineage"
        ),
    )
    assert set(resolved.lineage(str(child.pk)).values_list("pk", flat=True)) == {root.pk, child.pk}
    assert set(resolved.lineage(str(bare.pk)).values_list("pk", flat=True)) == {bare.pk}
    assert not resolved.lineage("999999").exists()
    assert list(
        backend.lookup_subjects(resource=node_ref(child), action="lineal", subject_type="auth/user")
    ) == [actor]


def test_reparent_is_visible_to_the_next_read(backend):
    with sudo(reason="lineage fixtures"):
        alice, bob = (get_user_model().objects.create(username=name) for name in ("a", "b"))
        space = TreeSpace.objects.create(name="s")
        left = add_node(None, space=space, owner=alice)
        right = add_node(None, space=space, owner=bob)
        moved = add_node(left, space=space)
        below = add_node(moved, space=space)
    assert {str(moved.pk), str(below.pk)} <= accessible(backend, user(alice), "lineal", "tree/node")
    with sudo(reason="reparent fixture"):
        old = moved.path
        moved.parent = right
        moved.path = path_of(right, moved.pk)
        moved.save()
        TreeNode.objects.filter(path__startswith=old).update(
            path=Replace(F("path"), Value(old), Value(moved.path))
        )
    for node in (moved, below):
        assert not backend.check_access(
            subject=user(alice), action="lineal", resource=node_ref(node)
        ).allowed
        assert backend.check_access(
            subject=user(bob), action="lineal", resource=node_ref(node)
        ).allowed
    assert accessible(backend, user(alice), "lineal", "tree/node") == {str(left.pk)}
    assert accessible(backend, user(bob), "lineal", "tree/node") == {
        str(node.pk) for node in (right, moved, below)
    }


def test_writes_to_path_or_scope_need_write_on_every_row_they_move(backend):
    """``write = base`` here: an owner can write their own rows, not the rows below them."""
    with sudo(reason="lineage fixtures"):
        alice, bob = (get_user_model().objects.create(username=name) for name in ("a", "b"))
        space, other = TreeSpace.objects.create(name="s"), TreeSpace.objects.create(name="o")
        mine = add_node(None, space=space, owner=alice)
        target = add_node(None, space=space, owner=alice)
        theirs = add_node(mine, space=space, owner=bob)
        lone = add_node(None, space=space, owner=alice)
        unrelated = add_node(None, space=space, owner=bob)
    # Moving a row moves the lineage of every row below it.
    mine.parent = target
    mine.path = path_of(target, mine.pk)
    with pytest.raises(PermissionDenied):
        mine.with_actor(user(alice)).save()
    # A leaf whose subtree is its own moves under its owner.
    lone.parent = target
    lone.path = path_of(target, lone.pk)
    lone.with_actor(user(alice)).save()
    # A path that makes a row the ancestor of other rows needs write on them.
    hijack = TreeNode._base_manager.get(pk=target.pk)
    hijack.path = "/"
    with pytest.raises(PermissionDenied):
        hijack.with_actor(user(alice)).save()
    with pytest.raises(PermissionDenied):
        TreeNode.objects.with_actor(user(alice)).filter(pk=target.pk).update(path="/")
    # A scope change moves the row out of its ancestors' subtree.
    with pytest.raises(PermissionDenied):
        TreeNode.objects.with_actor(user(alice)).filter(pk=mine.pk).update(space=other)
    TreeNode.objects.with_actor(user(alice)).filter(pk=lone.pk).update(space=other)
    # The subtree rewrite of an expression cannot be read by the gate.
    with pytest.raises(PermissionDenied):
        TreeNode.objects.with_actor(user(alice)).filter(pk=lone.pk).update(
            path=Replace(F("path"), Value("/"), Value("/"))
        )
    # Under sudo nothing is gated.
    with sudo(reason="hierarchy rewrite"):
        TreeNode.objects.filter(pk=unrelated.pk).update(path="/")
    assert TreeNode._base_manager.get(pk=theirs.pk).path.startswith(
        TreeNode._base_manager.get(pk=mine.pk).path
    )


@pytest.mark.parametrize("space_of", ["parent", "none", "other"])
def test_check_new_reads_an_unsaved_rows_ancestors(backend, space_of):
    with sudo(reason="lineage fixtures"):
        alice, bob = (get_user_model().objects.create(username=name) for name in ("a", "b"))
        space, other = TreeSpace.objects.create(name="s"), TreeSpace.objects.create(name="o")
        root = add_node(None, space=space, owner=alice)
        middle = add_node(root, space=space)
    backend.write_relationships([RelationshipTuple(node_ref(middle), "viewer", user(bob))])
    definition = backend.schema().get_definition("tree/node")
    candidate_space = {"parent": space, "none": None, "other": other}[space_of]
    candidate = TreeNode(parent=middle, space=candidate_space)
    overlay = proposed_forward_relationships(
        candidate,
        definition,
        required_relations=frozenset({"lineage", "owner", "parent", "viewer"}),
    )
    inherited = space_of == "parent"
    assert overlay["lineage"] == (
        tuple(sorted((SubjectRef.of("tree/node", str(n.pk)) for n in (root, middle)), key=str))
        if inherited
        else ()
    )
    for actor in (user(alice), user(bob)):
        lineal = check_new(
            subject=actor, action="lineal", resource_type="tree/node", relationships=overlay
        )
        recursive = check_new(
            subject=actor, action="recursive", resource_type="tree/node", relationships=overlay
        )
        assert lineal.allowed is inherited
        # Within one scope the two forms agree; the recursion does not test the scope.
        assert recursive.allowed is True
    # The candidate itself is in its own lineage: its owner holds it.
    own = TreeNode(parent=None, space=space, owner=bob)
    overlay = proposed_forward_relationships(
        own, definition, required_relations=frozenset({"lineage", "owner"})
    )
    assert overlay["lineage"] == ()
    assert check_new(
        subject=user(bob), action="lineal", resource_type="tree/node", relationships=overlay
    ).allowed
    assert not check_new(
        subject=user(alice), action="lineal", resource_type="tree/node", relationships=overlay
    ).allowed


def test_create_gate_preflights_through_the_parents_lineage(backend):
    install_schema(
        parse_zed(
            SCHEMA.replace(
                "permission write = base",
                "permission write = lineal\n    permission create = lineal",
            )
        ),
        backend=backend,
    )
    with sudo(reason="lineage fixtures"):
        alice, bob = (get_user_model().objects.create(username=name) for name in ("a", "b"))
        space = TreeSpace.objects.create(name="s")
        root = add_node(None, space=space, owner=alice)
        middle = add_node(root, space=space)
    TreeNode(parent=middle, space=space).with_actor(user(alice)).save()
    with pytest.raises(PermissionDenied):
        TreeNode(parent=middle, space=space).with_actor(user(bob)).save()
    # Bob may create a root he owns: the candidate is in its own lineage.
    TreeNode(space=space, owner=bob).with_actor(user(bob)).save()
    # An unresolved parent is unknown, never empty.
    with pytest.raises(PermissionDenied):
        TreeNode(parent_id=F("pk"), space=space).with_actor(user(alice)).save()


def test_directive_codec_rendering_and_live_types():
    schema = parse_zed(SCHEMA)
    relation = next(r for r in schema.get_definition("tree/node").relations if r.name == "lineage")
    assert relation.backing == LineageBinding("path", "parent", ("space",))
    persisted = backing_to_dict(relation.backing)
    assert persisted == {"kind": "lineage", "path": "path", "parent": "parent", "scope": ["space"]}
    assert backing_from_dict(json.loads(json.dumps(persisted))) == relation.backing
    assert backing_to_dict(LineageBinding("path", "parent")) == {
        "kind": "lineage",
        "path": "path",
        "parent": "parent",
    }
    rendered = render_zed(schema)
    canonical = '{"parent":"parent","path":"path","scope":["space"]}'
    assert f"relation lineage: tree/node // rebac:lineage={canonical}" in rendered
    assert render_zed(parse_zed(rendered)) == rendered
    assert "rebac:lineage" not in render_zed(schema, include_backing=False)
    assert {"tree/node", "tree/leaf"} <= live_backed_resource_types(schema)
    assert not validate_schema(schema)


@pytest.mark.parametrize(
    "body",
    [
        '"path"',
        "{}",
        '{"path":"path"}',
        '{"parent":"parent"}',
        '{"path":"path","parent":"parent","scope":"space"}',
        '{"path":"path","parent":"parent","scope":["space","space"]}',
        '{"path":"path","parent":"path"}',
        '{"path":"path","parent":"parent","scope":["path"]}',
        '{"path":"path","parent":"parent","kind":"lineage"}',
        '{"path":"path","parent":"parent","filters":{}}',
        '{"path":"a__b","parent":"parent"}',
    ],
)
def test_directive_refuses_malformed_bodies(body):
    with pytest.raises(ParseError):
        parse_zed(
            f"definition tree/node {{\n relation lineage: tree/node // rebac:lineage={body}\n}}"
        )


def test_validation_refuses_another_subject_type():
    schema = parse_zed(
        "definition tree/leaf {}\n"
        f"definition tree/node {{\n relation lineage: tree/leaf // rebac:lineage={LINEAGE}\n}}"
    )
    assert any("must name its own type" in error for error in validate_schema(schema))


@pytest.mark.parametrize(
    "body,message",
    [
        ('{"path":"name","parent":"parent","scope":["missing"]}', "missing scope field"),
        ('{"path":"space","parent":"parent"}', "CharField or TextField"),
        ('{"path":"path","parent":"owner"}', "foreign key to TreeNode"),
        ('{"path":"path","parent":"name"}', "foreign key to TreeNode"),
        ('{"path":"missing","parent":"parent"}', "missing path field"),
    ],
)
def test_e009_reports_columns_that_do_not_fit(backend, body, message):
    backend.set_schema(parse_zed(SCHEMA.replace(LINEAGE, body)))
    issues = [issue for issue in check_field_backed_relations() if issue.id == "rebac.E009"]
    assert any(message in issue.msg for issue in issues), [issue.msg for issue in issues]
    with pytest.raises(SchemaError, match=r"rebac\.E009"):
        backend.has_access(subject=user(1), action="lineal", resource=ObjectRef("tree/node", "1"))
    # A permission that does not reach the relation is still decided.
    assert not backend.has_access(
        subject=user(1), action="base", resource=ObjectRef("tree/node", "1")
    )


def test_e009_refuses_an_arrow_to_a_recursive_permission(backend):
    backend.set_schema(
        parse_zed(
            SCHEMA.replace(
                "permission lineal = lineage->base", "permission lineal = lineage->recursive"
            )
        )
    )
    issues = [issue for issue in check_field_backed_relations() if issue.id == "rebac.E009"]
    assert any("lineage->recursive" in issue.msg for issue in issues)
    install_schema(parse_zed(SCHEMA), backend=backend)
    assert not [issue for issue in check_field_backed_relations() if issue.id == "rebac.E009"]


def test_tuple_writes_and_model_hooks_cannot_supply_the_relation(backend):
    with pytest.raises(SchemaError, match="lineage-backed"):
        backend.write_relationships(
            [
                RelationshipTuple(
                    ObjectRef("tree/node", "1"), "lineage", SubjectRef.of("tree/node", "2")
                )
            ]
        )


def test_watch_map_names_the_path_and_scope_columns():
    watched = watched_for(parse_zed(SCHEMA))["testapp.treenode"]
    assert {"path", "space", "space_id"} <= watched.fields


@pytest.mark.parametrize(
    "mechanism",
    [
        {"REBAC_BOUNDED_WALK": "decide"},
        {"REBAC_BOUNDED_WALK": "prove"},
        {"REBAC_ROW_SCOPE": "always"},
        {"REBAC_CHECK_ROW_SCOPE": True},
        {"REBAC_STRUCTURAL_PREFETCH": True},
    ],
    ids=lambda mechanism: "-".join(f"{key}={value}" for key, value in mechanism.items()),
)
@override_settings(REBAC_DEPTH_LIMIT=DEPTH)
def test_read_mechanisms_leave_the_lineage_to_the_compiled_statement(backend, mechanism):
    forest = build_forest(backend, seed=7, extra=12)
    node_ids = [str(node.pk) for node in forest.nodes]
    expected = {
        actor: accessible(backend, actor, "recursive", "tree/node") for actor in forest.actors
    }
    with override_settings(**mechanism):
        for actor in forest.actors:
            scoped = TreeNode.objects.with_actor(actor).with_action("lineal")
            assert {str(pk) for pk in scoped.values_list("pk", flat=True)} == expected[actor]
            assert (
                backend.held(
                    subject=actor, action="lineal", resource_type="tree/node", ids=node_ids
                )
                == expected[actor]
            )
            for node in forest.nodes[::7]:
                assert backend.check_access(
                    subject=actor, action="lineal", resource=node_ref(node)
                ).allowed is (str(node.pk) in expected[actor])


def test_folder_and_page_shapes_parse():
    """The two shapes ZED.md documents, as plain fragments."""
    schema = parse_zed(
        """
        definition storage/folder {
            relation drive:   storage/drive  // rebac:field=drive
            relation owner:   auth/user      // rebac:field=owner
            relation lineage: storage/folder // rebac:lineage={"path":"path","parent":"parent","scope":["drive"]}
            permission tree_owner = owner
            permission read  = drive->read + lineage->tree_owner
            permission write = drive->write + lineage->tree_owner
        }
        definition knowledge/page {
            relation vault:   knowledge/vault // rebac:field=vault
            relation viewer:  auth/user | auth/group#member
            relation lineage: knowledge/page  // rebac:lineage={"path":"path","parent":"parent","scope":["vault"]}
            permission read_granted = lineage->viewer + vault->read
        }
        """
    )
    assert not validate_schema(schema, allow_undefined_types=True)
    folder, page = (
        next(r for r in schema.get_definition(name).relations if r.name == "lineage").backing
        for name in ("storage/folder", "knowledge/page")
    )
    assert folder == LineageBinding("path", "parent", ("drive",))
    assert page == LineageBinding("path", "parent", ("vault",))


def test_a_caveated_ancestor_grant_is_conditional_below_it(backend):
    pytest.importorskip("celpy")
    caveated = SCHEMA.replace(
        "relation viewer: auth/user | auth/group#member",
        "relation viewer: auth/user | auth/group#member | auth/user with level_ok",
    )
    install_schema(
        parse_zed("caveat level_ok(level int) { level > 2 }\n" + caveated), backend=backend
    )
    with sudo(reason="lineage fixtures"):
        space = TreeSpace.objects.create(name="s")
        root = add_node(None, space=space)
        child = add_node(root, space=space)
    backend.write_relationships(
        [RelationshipTuple(node_ref(root), "viewer", user(7), caveat_name="level_ok")]
    )
    result = backend.check_access(subject=user(7), action="lineal", resource=node_ref(child))
    assert result.result is PermissionResult.CONDITIONAL_PERMISSION
    assert result.conditional_on == ("level",)
    assert backend.check_access(
        subject=user(7), action="lineal", resource=node_ref(child), context={"level": 3}
    ).allowed
    assert not backend.check_access(
        subject=user(7), action="lineal", resource=node_ref(child), context={"level": 1}
    ).allowed
    assert str(child.pk) not in accessible(backend, user(7), "lineal", "tree/node")


@pytest.mark.django_db(transaction=True)
def test_a_reparent_is_seen_inside_one_evaluator_scope(backend):
    with sudo(reason="lineage fixtures"):
        owner = get_user_model().objects.create(username="owner")
        space = TreeSpace.objects.create(name="s")
        held_root = add_node(None, space=space, owner=owner)
        other_root = add_node(None, space=space)
        moved = add_node(other_root, space=space)
    with evaluator_scope() as evaluator:
        for parent in (held_root, other_root, held_root):
            with sudo(reason="reparent fixture"):
                TreeNode.objects.filter(pk=moved.pk).update(
                    parent=parent, path=path_of(parent, moved.pk)
                )
            allowed = parent is held_root
            assert (
                evaluator.check(
                    backend, subject=user(owner), action="lineal", resource=node_ref(moved)
                ).allowed
                is allowed
            )
            assert (
                TreeNode.objects.with_actor(user(owner))
                .with_action("lineal")
                .filter(pk=moved.pk)
                .exists()
                is allowed
            )


def test_model_hooks_cannot_supply_the_lineage(backend, monkeypatch):
    install_schema(
        parse_zed(
            SCHEMA.replace(
                "permission write = base",
                "permission write = lineal\n    permission create = lineal",
            )
        ),
        backend=backend,
    )
    monkeypatch.setattr(
        TreeNode,
        "proposed_relationships",
        lambda self, using=None: {"lineage": [SubjectRef.of("tree/node", "1")]},
    )
    with pytest.raises(SchemaError, match="lineage-backed"):
        TreeNode(space=None).with_actor(user(1)).save()


# ---------- Review fixes ----------

CHILD = """
definition tree/child {
    relation node: tree/node // rebac:field=treenode_ptr
    permission read = node->read
    permission write = node->write
}
"""


def lineage_of(backend) -> object:
    definition = backend.schema().get_definition("tree/node")
    relation = next(r for r in definition.relations if r.name == "lineage")
    return resolve_lineage_backing(definition, relation)


def add_child(parent: TreeNode | None, *, space: TreeSpace, **values: object) -> TreeChild:
    node = TreeChild.objects.create(parent=parent, space=space, **values)
    node.path = path_of(parent, node.pk)
    node.save(update_fields=["path"])
    return node


def test_multi_table_children_and_proxies_gate_the_subtree(backend):
    install_schema(parse_zed(SCHEMA + CHILD), backend=backend)
    with sudo(reason="lineage fixtures"):
        alice, bob = (get_user_model().objects.create(username=name) for name in ("a", "b"))
        space = TreeSpace.objects.create(name="s")
        target = add_node(None, space=space, owner=alice)
        mine = add_child(None, space=space, owner=alice)
        theirs = add_node(mine, space=space, owner=bob)
        lone = add_child(None, space=space, owner=alice)
    refused = {"tree/node": str(theirs.pk)}

    def denied(write) -> None:
        with pytest.raises(BackedEdgeDenied) as caught:
            write()
        assert caught.value.resource.resource_id == refused["tree/node"]

    # A move through the child's own save reaches the subtree of its node row.
    moved = TreeChild._base_manager.get(pk=mine.pk)
    moved.parent = target
    moved.path = path_of(target, mine.pk)
    denied(moved.with_actor(user(alice)).save)
    path_only = TreeChild._base_manager.get(pk=mine.pk)
    path_only.path = "/"
    denied(path_only.with_actor(user(alice)).save)
    denied(lambda: TreeChild.objects.with_actor(user(alice)).filter(pk=mine.pk).update(path="/"))
    # A proxy writes the node's own row.
    proxy = TreeProxy._base_manager.get(pk=mine.pk)
    proxy.path = "/"
    denied(proxy.with_actor(user(alice)).save)
    # A child whose subtree is its own moves under its owner.
    leaf = TreeChild._base_manager.get(pk=lone.pk)
    leaf.parent = target
    leaf.path = path_of(target, lone.pk)
    leaf.with_actor(user(alice)).save()
    assert TreeNode._base_manager.get(pk=lone.pk).path == path_of(target, lone.pk)


def test_check_new_refuses_a_candidate_path_outside_its_parents_tree(backend):
    with sudo(reason="lineage fixtures"):
        alice, bob = (get_user_model().objects.create(username=name) for name in ("a", "b"))
        space = TreeSpace.objects.create(name="s")
        private = add_node(None, space=space, owner=alice)
        shared = add_node(None, space=space)
    backend.write_relationships([RelationshipTuple(node_ref(shared), "viewer", user(bob))])
    definition = backend.schema().get_definition("tree/node")
    required = frozenset({"lineage", "owner"})

    def decided(path: str) -> tuple[tuple[SubjectRef, ...] | None, bool]:
        candidate = TreeNode(parent=shared, space=space, path=path)
        overlay = proposed_forward_relationships(candidate, definition, required_relations=required)
        result = check_new(
            subject=user(bob), action="lineal", resource_type="tree/node", relationships=overlay
        )
        return overlay["lineage"], result.allowed

    # The candidate's own path places it under alice's private row: nothing is inherited.
    assert decided(private.path + "777777/") == ((), False)
    # A path that agrees with the parent, or none, inherits through the parent.
    assert decided(shared.path + "777777/") == ((SubjectRef.of("tree/node", str(shared.pk)),), True)
    assert decided("")[1] is True
    unresolved = TreeNode(parent=shared, space=space, path=F("name"))
    assert (
        proposed_forward_relationships(unresolved, definition, required_relations=required)[
            "lineage"
        ]
        is None
    )
    # The create gate decides on the same overlay.
    install_schema(
        parse_zed(
            SCHEMA.replace(
                "permission write = base",
                "permission write = lineal\n    permission create = lineal",
            )
        ),
        backend=backend,
    )
    with pytest.raises(PermissionDenied):
        TreeNode(parent=shared, space=space, path=private.path + "777777/").with_actor(
            user(bob)
        ).save()
    TreeNode(parent=shared, space=space, path=shared.path + "777777/").with_actor(user(bob)).save()


def test_an_insert_whose_path_is_an_ancestor_of_stored_rows_needs_write_on_them(backend):
    install_schema(
        parse_zed(
            SCHEMA.replace(
                "permission write = base", "permission write = base\n    permission create = lineal"
            )
        ),
        backend=backend,
    )
    with sudo(reason="lineage fixtures"):
        alice, bob = (get_user_model().objects.create(username=name) for name in ("a", "b"))
        space = TreeSpace.objects.create(name="s")
        add_node(None, space=space, owner=bob)
    # Alice may create a root she owns, but not at a path above bob's rows.
    with pytest.raises(PermissionDenied):
        TreeNode(space=space, owner=alice, path="/").with_actor(user(alice)).save()
    TreeNode(space=space, owner=alice).with_actor(user(alice)).save()


def assert_exact_unencoded_prefixes(backend):
    with sudo(reason="lineage fixtures"):
        owner = get_user_model().objects.create(username="owner")
        space = TreeSpace.objects.create(name="s")
        rows = {}
        for name, path in (
            ("upper", "/A/"),
            ("lower", "/a/x/"),
            ("underscore", "/a_/"),
            ("plain", "/ab/x/"),
            ("percent", "/a%/"),
            ("other", "/aQQ/x/"),
            ("accent", "/é/"),
            ("decomposed", "/e\u0301/x/"),
        ):
            rows[name] = TreeNode.objects.create(space=space, path=path)
        TreeNode.objects.filter(
            pk__in=[rows[n].pk for n in ("upper", "underscore", "percent", "accent")]
        ).update(owner=owner)
    actor = user(owner)
    expected = {str(rows[name].pk) for name in ("upper", "underscore", "percent", "accent")}
    assert accessible(backend, actor, "lineal", "tree/node") == expected
    assert (
        backend.held(
            subject=actor,
            action="lineal",
            resource_type="tree/node",
            ids=[str(n.pk) for n in rows.values()],
        )
        == expected
    )
    assert set(
        TreeNode.objects.with_actor(actor).with_action("lineal").values_list("pk", flat=True)
    ) == {int(pk) for pk in expected}
    annotated = dict(
        TreeNode._base_manager.annotate(
            allowed=permission_expression(TreeNode, "lineal", actor=actor)
        ).values_list("pk", "allowed")
    )
    for row in rows.values():
        allowed = str(row.pk) in expected
        assert (
            backend.check_access(subject=actor, action="lineal", resource=node_ref(row)).allowed
            is allowed
        )
        assert annotated[row.pk] is allowed
    # The diagnostic uses the same exact prefix, including on SQLite.
    assert list(lineage_of(backend).disagreements()) == []


def test_unencoded_prefix_escapes_like_wildcards_and_is_exact_on_all_surfaces(backend):
    assert_exact_unencoded_prefixes(backend)


def test_lineage_check_reports_a_missing_path_delimiter(backend):
    with sudo(reason="malformed undeclared paths"):
        TreeNode.objects.create(path="1")
        other_root = TreeNode.objects.create(path="10")
    assert list(lineage_of(backend).disagreements()) == [
        (str(other_root.pk), "another row's path is a prefix of this root's")
    ]


def test_a_stale_path_keeps_its_former_ancestors_grants_and_the_check_finds_it(backend):
    """The column is the application's: a parent moved without its path widens."""
    with sudo(reason="lineage fixtures"):
        owner = get_user_model().objects.create(username="owner")
        space = TreeSpace.objects.create(name="s")
        root = add_node(None, space=space, owner=owner)
        child = add_node(root, space=space)
        TreeNode.objects.filter(pk=child.pk).update(parent=None)
    assert backend.check_access(
        subject=user(owner), action="lineal", resource=node_ref(child)
    ).allowed
    assert not backend.check_access(
        subject=user(owner), action="recursive", resource=node_ref(child)
    ).allowed
    assert list(lineage_of(backend).disagreements()) == [
        (str(child.pk), "another row's path is a prefix of this root's")
    ]


def test_disagreements_name_every_way_a_path_can_part_from_its_parent(backend):
    forest = build_forest(backend, seed=11, extra=20)
    resolved = lineage_of(backend)
    # A maintained forest, NULL scopes included, agrees everywhere, in any batch size.
    assert list(resolved.disagreements()) == []
    assert list(resolved.disagreements(batch=7)) == []
    with sudo(reason="lineage fixtures"):
        space = TreeSpace.objects.create(name="extra")
        root = add_node(None, space=space)
        cases = {
            "its path does not extend its parent's": add_node(root, space=space),
            "its scope differs from its parent's": add_node(root, space=space),
            "another row's path lies between its parent's and its own": add_node(root, space=space),
        }
        stale, crossed, skipped = cases.values()
        TreeNode.objects.filter(pk=stale.pk).update(path=f"/{stale.pk:06d}/")
        TreeNode.objects.filter(pk=crossed.pk).update(space=None)
        between = add_node(root, space=space)
        TreeNode.objects.filter(pk=skipped.pk).update(path=between.path + f"{skipped.pk:06d}/")
        orphan_parent = TreeNode.objects.create(space=space)
        cases["its path is empty"] = orphan_parent
        cases["its parent has no path"] = add_node(orphan_parent, space=space)
    found = dict(resolved.disagreements(batch=5))
    assert found == {str(node.pk): reason for reason, node in cases.items()}
    assert len(forest.nodes) == 39


def test_lineage_check_command(backend):
    with sudo(reason="lineage fixtures"):
        space = TreeSpace.objects.create(name="s")
        root = add_node(None, space=space)
        child = add_node(root, space=space)
        TreeNode.objects.filter(pk=child.pk).update(path=f"/{child.pk:06d}/")
    out = io.StringIO()
    call_command("rebac", "lineage-check", stdout=out)
    assert f"tree/node:{child.pk}: its path does not extend its parent's" in out.getvalue()
    assert "tree/node#lineage: 1 row(s) disagree" in out.getvalue()
    with pytest.raises(CommandError, match="1 row"):
        call_command("rebac", "lineage-check", "--check", stdout=io.StringIO())
    # A type that declares no lineage yet is checked from the columns named.
    out = io.StringIO()
    call_command(
        "rebac",
        "lineage-check",
        "tree/node",
        "--path=path",
        "--parent=parent",
        "--scope=space",
        "--limit=0",
        stdout=out,
    )
    assert out.getvalue() == "tree/node#lineage: 1 row(s) disagree\n"
