"""Policy graph validation before any live predicate is built."""

from __future__ import annotations

import pytest

from rebac.compile.program import CompileProgram
from rebac.errors import SchemaError
from rebac.schema import parse_zed


def test_linear_positive_recursion_is_accepted():
    schema = parse_zed(
        """
        definition auth/user {}
        definition test/folder {
            relation owner: auth/user
            relation parent: test/folder
            permission read = owner + parent->read
        }
        """
    )
    program = CompileProgram.build(schema)
    assert ("test/folder", "read") in program.recursive
    assert ("test/folder", "parent") in program.reachable(("test/folder", "read"))


def test_negative_internal_recursive_edge_is_rejected():
    schema = parse_zed(
        """
        definition test/folder {
            relation parent: test/folder
            permission read = authenticated - parent->read
        }
        """
    )
    with pytest.raises(SchemaError, match="exclusion dependency"):
        CompileProgram.build(schema)


def test_negative_external_recursive_edge_is_allowed():
    schema = parse_zed(
        """
        definition auth/user {}
        definition test/folder {
            relation owner: auth/user
            relation parent: test/folder
            permission read = owner + parent->read
            permission no_read = authenticated - read
        }
        """
    )
    program = CompileProgram.build(schema)
    assert ("test/folder", "no_read") not in program.recursive


def test_nonlinear_cycle_is_rejected():
    schema = parse_zed(
        """
        definition test/folder {
            relation parent: test/folder
            permission read = parent->read + parent->read
        }
        """
    )
    with pytest.raises(SchemaError, match="nonlinear"):
        CompileProgram.build(schema)


def test_duplicate_allowed_subject_dispatch_is_one_recursive_edge():
    schema = parse_zed(
        """
        caveat conditional(ok bool) { ok }
        definition auth/user {}
        definition test/folder {
            relation owner: auth/user
            relation parent: test/folder | test/folder with conditional
            permission read = owner + parent->read
        }
        definition test/group {
            relation member: auth/user | test/group#member | test/group#member with conditional
        }
        """
    )
    program = CompileProgram.build(schema)
    assert [dep.target for dep in program.dependencies[("test/folder", "read")]].count(
        ("test/folder", "read")
    ) == 1
    assert [dep.target for dep in program.dependencies[("test/group", "member")]].count(
        ("test/group", "member")
    ) == 1
    assert {("test/folder", "read"), ("test/group", "member")} <= program.recursive


def test_alias_cycle_can_have_an_external_arrow_without_structural_recursion():
    program = CompileProgram.build(
        parse_zed("""
        definition auth/user {}
        definition test/group { relation member: auth/user }
        definition test/folder {
            relation owner: test/group
            permission read = alias
            permission alias = read + owner->member
        }
    """)
    )
    assert program.alias_cycles == {("test/folder", "read"), ("test/folder", "alias")}
    assert not program.recursive


def test_alias_in_a_component_with_a_traversal_is_structural():
    program = CompileProgram.build(
        parse_zed("""
        definition test/folder {
            relation parent: test/folder
            permission read = alias
            permission alias = parent->read
        }
    """)
    )
    assert program.recursive == {("test/folder", "read"), ("test/folder", "alias")}
    assert not program.alias_cycles


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("viewer + admin->member", True),
        ("viewer & admin->member", True),
        ("admin->member - viewer", True),
        ("viewer - admin->member", False),
        ("viewer - (viewer - admin->member)", False),
        ("admin", False),
    ],
)
def test_constant_questions_follow_granting_syntax(expression, expected):
    program = CompileProgram.build(
        parse_zed(
            """
            definition auth/user {}
            definition org/role { relation member: auth/user }
            definition blog/post {
                relation viewer: auth/user
                relation admin: org/role // rebac:const=admin
                permission read = """
            + expression
            + "\n}"
        )
    )
    root = ("blog/post", "read")
    reach, inherited = program.reachable(root), program.inherited_targets(root)
    questions = program.constant_questions(root)
    assert questions == ((("org/role", "member", "admin"),) if expected else ())
    assert program.constant_questions(root) is questions
    assert program.reachable(root) == reach
    assert program.inherited_targets(root) == inherited


@pytest.mark.parametrize(
    ("declaration", "root"),
    [
        ("relation parent: blog/folder", ("blog/post", "stored")),
        (
            "relation parent: blog/folder // rebac:field=collections",
            ("blog/post", "stored"),
        ),
        (
            "relation parent: blog/folder // rebac:field=target",
            ("test/attachment", "read"),
        ),
    ],
)
def test_questions_follow_stored_multi_valued_and_generic_arrows(declaration, root):
    program = CompileProgram.build(
        parse_zed(
            """
            definition auth/user {}
            definition org/role { relation member: auth/user }
            definition blog/folder {
                relation admin: org/role // rebac:const=admin
                permission read = admin->member
            }
            definition """
            + root[0]
            + " {\n"
            + declaration
            + f"\npermission {root[1]} = parent->read\n}}"
        )
    )
    assert program.constant_questions(root) == (("org/role", "member", "admin"),)


def test_questions_follow_aliases_and_recursive_targets_in_sorted_order():
    schema = parse_zed(
        """
        definition auth/user {}
        definition org/role {
            relation direct: auth/user
            relation includes: org/role
            permission member = direct + includes->member
        }
        definition blog/folder {
            relation first: org/role // rebac:const=staff
            relation second: org/role // rebac:const=admin
            relation duplicate: org/role // rebac:const=admin
            permission read = ((first->member + second->member) + duplicate->member)
            permission alias = read
        }
        definition blog/post {
            relation folder: blog/folder
            permission read = folder->alias
        }
        """
    )
    program = CompileProgram.build(schema)
    expected = (("org/role", "member", "admin"), ("org/role", "member", "staff"))
    assert ("org/role", "member") in program.recursive
    assert program.constant_questions(("blog/post", "read")) == expected
    schema.definitions.reverse()
    assert CompileProgram.build(schema).constant_questions(("blog/folder", "alias")) == expected


def test_filtered_questions_keep_only_target_identity_and_invalid_backings_are_skipped():
    program = CompileProgram.build(
        parse_zed(
            """
            definition auth/user {}
            definition org/role { relation member: auth/user }
            definition blog/post {
                relation filtered: org/role // rebac:const={"target_id":"admin","filters":{"title":"public"}}
                relation invalid: org/role // rebac:const={"target_id":"other","filters":{"missing":true}}
                permission read = filtered->member + invalid->member
            }
            """
        )
    )
    assert program.constant_questions(("blog/post", "read")) == (("org/role", "member", "admin"),)


def test_question_discovery_keeps_tagged_subtrees():
    from rebac.composition import ArmTag, TaggedComposition

    schema = parse_zed(
        """
        definition auth/user {}
        definition org/role { relation member: auth/user }
        definition blog/post {
            relation admin: org/role // rebac:const=admin
            permission read = admin->member + authenticated
        }
        """
    )
    permission = schema.get_permission("blog/post", "read")
    assert permission is not None
    tagged = TaggedComposition(schema, {id(permission.expression): ArmTag(None, "tagged")}, {})
    assert CompileProgram.build(schema, tagged=tagged).constant_questions(
        ("blog/post", "read")
    ) == (("org/role", "member", "admin"),)
