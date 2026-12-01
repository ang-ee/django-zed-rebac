"""A subject lookup walks a program kept with the policy.

``lookup_subjects`` finds its candidates by walking the policy from the
resource (``named_subjects``). The walk needs to know which permissions are
recursive, from the schema's compiled program, and built that program from
the whole schema at every call. The program is now built once per policy and
kept with it: a lookup of a policy already in use builds none, and answers as
before.
"""

from __future__ import annotations

import pytest

from rebac import ObjectRef, RelationshipTuple, SubjectRef
from rebac.compile import read
from rebac.compile.program import CompileProgram
from rebac.testing import install_schema

pytestmark = pytest.mark.django_db

ALICE = SubjectRef.of("auth/user", "alice")
BOB = SubjectRef.of("auth/user", "bob")
POST = ObjectRef("blog/post", "1")
SCHEMA = """
definition auth/user {}
definition auth/group {
    relation member: auth/user | auth/group#member
}
definition blog/folder {
    relation parent: blog/folder
    relation viewer: auth/user | auth/group#member
    permission read = viewer + parent->read
}
definition blog/post {
    relation folder: blog/folder
    relation viewer: auth/user
    permission read = viewer + folder->read
}
"""


@pytest.fixture
def local():
    backend = install_schema(SCHEMA)
    backend.write_relationships(
        [
            RelationshipTuple(POST, "viewer", ALICE),
            RelationshipTuple(POST, "folder", SubjectRef.of("blog/folder", "child")),
            RelationshipTuple(
                ObjectRef("blog/folder", "child"), "parent", SubjectRef.of("blog/folder", "root")
            ),
            RelationshipTuple(
                ObjectRef("blog/folder", "root"),
                "viewer",
                SubjectRef.of("auth/group", "staff", "member"),
            ),
            RelationshipTuple(ObjectRef("auth/group", "staff"), "member", BOB),
        ]
    )
    read.reset()
    return backend


def _builds(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    built: list[object] = []
    original = CompileProgram.build.__func__  # type: ignore[attr-defined]

    def counting(cls: type[CompileProgram], schema: object, **kwargs: object) -> CompileProgram:
        built.append(schema)
        return original(cls, schema, **kwargs)

    monkeypatch.setattr(CompileProgram, "build", classmethod(counting))
    return built


def _subjects(local) -> list[SubjectRef]:
    return list(local.lookup_subjects(resource=POST, action="read", subject_type="auth/user"))


def test_a_lookup_of_a_policy_in_use_builds_no_program(local, monkeypatch):
    built = _builds(monkeypatch)
    first = _subjects(local)
    assert sorted(map(str, first)) == [str(ALICE), str(BOB)]
    after_first = len(built)
    assert after_first >= 1
    assert sorted(map(str, _subjects(local))) == sorted(map(str, first))
    assert len(built) == after_first


def test_the_kept_program_is_that_of_the_schema_the_lookup_walks(local):
    _subjects(local)
    policy = read._policy(local)
    [program] = policy.subjects
    rebuilt = CompileProgram.build(policy.snapshot.schema)
    assert program.recursive == rebuilt.recursive
    assert ("blog/folder", "read") in program.recursive
