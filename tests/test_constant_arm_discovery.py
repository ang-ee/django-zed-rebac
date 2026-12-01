"""A permission's constant arms are found once per policy and actor shape.

Finding them (``Compiler._find_constant_arms``) compiles the whole permission,
to learn whether it holds outright for the actor's shape. The answer was kept
on the compiler, and every statement a read builds (the witness of each key and
of each of its arms) makes a compiler of its own: an actor who holds a constant
arm, on the first read of a process or of a new grant profile, compiled the
whole permission once for each of those statements. The answer reads neither
the actor's profile nor its id, so it is now kept on the policy for each actor
shape, and reused by every statement, every profile and every actor of that
shape. Where a caveat verdict is in reach the permission compiled reads it, and
the answer is kept on the compiler only, as before.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

import pytest

from rebac import ObjectRef, RelationshipTuple, SubjectRef, backend, evaluator_scope, sudo
from rebac.actors import anonymous_actor
from rebac.compile import predicate, read
from rebac.testing import install_schema
from tests.test_constant_arms import ADMIN, MEMBER, _console, _install_console, _read, _shape
from tests.testapp.models import Post

pytestmark = [pytest.mark.django_db, pytest.mark.pg_delta]

SECOND_ADMIN = SubjectRef.of("auth/user", "second-admin")


def _found(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    """Each discovery made from now on: its actor, key and parametric flag."""
    calls: list[tuple[Any, ...]] = []
    original = predicate.Compiler._find_constant_arms

    def counting(self: predicate.Compiler, key: Any) -> Any:
        calls.append((self.actor, key, self.parametric))
        return original(self, key)

    monkeypatch.setattr(predicate.Compiler, "_find_constant_arms", counting)
    return calls


def _kept() -> dict[Any, Any]:
    return read._policy(backend()).constant_arms


def test_an_administrators_first_read_finds_each_keys_arms_once(monkeypatch):
    _local, _folders, posts = _install_console(_console())
    calls = _found(monkeypatch)
    with evaluator_scope():
        ids, _statements = _read(ADMIN)
    assert ids == [post.pk for post in posts]
    found = Counter((key, parametric) for _actor, key, parametric in calls)
    assert found and set(found.values()) == {1}, found


def test_another_profile_of_the_same_shape_reuses_the_arms(monkeypatch):
    """A second administrator holds one more kind of grant: its statements are built
    for its own profile, and none of them finds the arms again."""
    local, _folders, posts = _install_console(_console())
    local.write_relationships(
        [
            RelationshipTuple(ObjectRef("org/role", "admin"), "member", SECOND_ADMIN),
            RelationshipTuple(ObjectRef("blog/post", str(posts[0].pk)), "viewer", SECOND_ADMIN),
        ]
    )
    read.reset()
    calls = _found(monkeypatch)
    with evaluator_scope():
        assert _read(ADMIN)[0] == [post.pk for post in posts]
    first, statements = len(calls), len(read._statements)
    with evaluator_scope():
        assert _read(SECOND_ADMIN)[0] == [post.pk for post in posts]
    assert len(read._statements) > statements, "the second profile built no statement"
    assert len(calls) == first


def test_actors_of_another_shape_find_their_own_arms(monkeypatch):
    """The permission holds outright for an authenticated actor: no arm to witness. An
    anonymous actor is another shape, and its answer is its own."""
    install_schema(
        "\n".join(
            [
                "definition auth/user {}",
                "definition auth/anonymous {}",
                "definition org/role { relation member: auth/user }",
                "definition blog/post {",
                "    relation viewer: auth/user | auth/anonymous",
                "    relation admin: org/role // rebac:const=admin",
                "    permission read = viewer + authenticated + admin->member",
                "}",
            ]
        )
    )
    with sudo(reason="constant arm shapes"):
        posts = [Post.objects.create(title=f"post-{index}") for index in range(2)]
    read.reset()
    calls = _found(monkeypatch)
    with evaluator_scope():
        assert _read(MEMBER)[0] == [post.pk for post in posts]
        assert _read(anonymous_actor())[0] == []
    readers = {actor for actor, key, _parametric in calls if key == ("blog/post", "read")}
    assert readers == {MEMBER, anonymous_actor()}
    answers = {
        shape[2].authenticated: arms[("blog/post", "read")]
        for (shape, _parametric), arms in _kept().items()
        if ("blog/post", "read") in arms
    }
    assert answers[True] == () and len(answers[False]) == 1


def test_a_caveated_arm_keeps_its_answer_on_the_compiler(monkeypatch):
    """With a caveated membership in reach the permission compiled reads the verdicts:
    nothing is kept on the policy for it."""
    _shape("viewer + admin->member", "caveated")
    calls = _found(monkeypatch)
    with evaluator_scope():
        _read(ADMIN)
    assert calls
    assert not any(("blog/post", "read") in arms for arms in _kept().values())


def test_the_statements_are_those_compiled_without_the_kept_arms(monkeypatch):
    """Keeping the answer changes no statement: an administrator's and a member's reads send
    the SQL, with the parameters, that each compiler finding the arms for itself sends."""
    _install_console(_console())

    def reads() -> list[tuple[str, ...]]:
        read.reset()
        sent = []
        for actor in (ADMIN, MEMBER, SECOND_ADMIN):
            with evaluator_scope():
                sent.append(tuple(_read(actor)[1]))
        return sent

    kept = reads()
    original = read._Operation.compiler

    def finding_for_itself(self: read._Operation, *args: Any, **kwargs: Any) -> Any:
        compiler = original(self, *args, **kwargs)
        compiler._arm_memo = None
        return compiler

    monkeypatch.setattr(read._Operation, "compiler", finding_for_itself)
    own = reads()
    assert kept == own
