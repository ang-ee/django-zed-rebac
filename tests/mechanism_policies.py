"""Policies shaped like an application's, for the switchable read mechanisms (proposal 0020).

Flat groups, roles that admit groups, a constant administrator arm, grants to
users, groups and everyone, parents through foreign keys, and exclusions through
a filtered constant: every part is one the walk and the row scope read whole,
so a test over them exercises the mechanisms and not their fallback.
"""

from __future__ import annotations

import random
from typing import Any

import pytest

from rebac import ObjectRef, RelationshipTuple, SubjectRef
from tests.testapp.models import ScopeThread

MEMBER = SubjectRef.of("auth/user", "member")
ADMIN = SubjectRef.of("auth/user", "admin")
EVERYONE = SubjectRef.of("auth/user", "*")

FIXED = """
definition auth/user {}
definition auth/group { relation member: auth/user }
definition scope/role { relation member: auth/user | auth/group#member }
definition scope/thread {
    relation admin: scope/role // rebac:const=admin
    relation reader: auth/user | auth/group#member | auth/user:*
    relation team: scope/role#member
    relation blocked: auth/user | auth/group#member
    relation hidden: scope/thread // rebac:const={"target_id":"hidden","filters":{"label":"hidden"}}
    permission conceal = authenticated
    permission withheld = hidden->conceal
    permission granted = reader + team + admin->member
    permission read = (granted - withheld) - blocked
    permission both = reader & team
}
definition scope/message {
    relation thread: scope/thread // rebac:field=thread
    relation direct: auth/user
    permission read = thread->read + direct
}
definition scope/part {
    relation message: scope/message // rebac:field=message
    relation first: scope/message // rebac:field={"path":"message","filters":{"fragment_id":1}}
    permission read = message->read
    permission opening = first->read
}
"""


def seeds(count: int, fast: int = 6) -> list[Any]:
    """``count`` seeds: the first ``fast`` run in the default suite, the rest in the slow tier.

    A random-policy case reads every model as two actors under each setting,
    a third of a second apiece; the default suite keeps both generators and
    both storage layouts, and the slow tier the breadth.
    """
    return [
        seed if seed < fast else pytest.param(seed, marks=pytest.mark.slow) for seed in range(count)
    ]


def group(name: str) -> SubjectRef:
    return SubjectRef.of("auth/group", name, "member")


def role(name: str) -> SubjectRef:
    return SubjectRef.of("scope/role", name, "member")


def grant(
    type_: str, id_: object, relation: str, subject: SubjectRef = MEMBER
) -> RelationshipTuple:
    return RelationshipTuple(ObjectRef(type_, str(id_)), relation, subject)


def application_shaped(seed: int) -> tuple[str, list[RelationshipTuple], dict[int, str]]:
    """``(schema, tuples, thread labels)`` for one seed."""
    rng = random.Random(seed)

    def union(atoms: list[str]) -> str:
        return " + ".join(rng.sample(atoms, rng.randint(1, len(atoms))))

    def shaped(grants: list[str], denials: list[str]) -> str:
        shape = rng.choice(["union", "minus", "kept", "both", "nested"])
        if shape == "union":
            return union(grants)
        if shape == "minus":
            return f"({union(grants)}) - ({union(denials)})"
        if shape == "kept":
            return f"(({union(grants)}) - ({union(denials)})) + ({union(grants)})"
        if shape == "both":
            return f"({union(grants)}) & ({union(grants)})"
        return f"({union(grants)}) - (({union(denials)}) - ({union(grants)}))"

    thread_grants = ["reader", "editor", "team", "admin->member"]
    thread_denials = ["blocked", "withheld"]
    schema = f"""
definition auth/user {{}}
definition auth/group {{ relation member: auth/user }}
definition scope/role {{ relation member: auth/user | auth/group#member }}
definition scope/thread {{
    relation admin: scope/role // rebac:const=admin
    relation reader: auth/user | auth/group#member | auth/user:*
    relation editor: auth/user | auth/group#member
    relation team: scope/role#member
    relation blocked: auth/user | auth/group#member
    relation hidden: scope/thread // rebac:const={{"target_id":"hidden","filters":{{"label":"hidden"}}}}
    permission conceal = authenticated
    permission withheld = hidden->conceal
    permission write = {shaped(thread_grants, thread_denials)}
    permission read = {shaped([*thread_grants, "write"], thread_denials)}
}}
definition scope/message {{
    relation admin: scope/role // rebac:const=admin
    relation thread: scope/thread // rebac:field=thread
    relation direct: auth/user | auth/group#member
    relation banned: auth/user
    permission read = {shaped(["thread->read", "thread->write", "direct", "admin->member"], ["banned", "thread->withheld"])}
}}
definition scope/part {{
    relation message: scope/message // rebac:field=message
    relation first: scope/message // rebac:field={{"path":"message","filters":{{"fragment_id":1}}}}
    relation direct: auth/user
    permission read = {shaped(["message->read", "first->read", "direct"], ["first->read", "direct"])}
}}
"""
    candidates = [
        grant("auth/group", "g1", "member"),
        grant("auth/group", "g1", "member", ADMIN),
        grant("auth/group", "g2", "member"),
        grant("scope/role", "admin", "member", ADMIN),
        grant("scope/role", "admin", "member", group("g2")),
        grant("scope/role", "team", "member"),
        grant("scope/role", "team", "member", group("g1")),
        *(grant("scope/thread", n, "reader") for n in (1, 2, 3)),
        *(grant("scope/thread", n, "reader", group("g1")) for n in (1, 2)),
        grant("scope/thread", 2, "reader", EVERYONE),
        *(grant("scope/thread", n, "editor") for n in (1, 2)),
        grant("scope/thread", 1, "editor", group("g2")),
        *(grant("scope/thread", n, "team", role("team")) for n in (1, 2)),
        *(grant("scope/thread", n, "blocked") for n in (1, 2)),
        grant("scope/thread", 2, "blocked", group("g1")),
        *(grant("scope/message", n, "direct") for n in (1, 2, 3)),
        grant("scope/message", 3, "direct", group("g2")),
        *(grant("scope/message", n, "banned") for n in (1, 3)),
        *(grant("scope/part", n, "direct") for n in (1, 2, 3)),
    ]
    tuples = [item for item in candidates if rng.random() < 0.4]
    labels = {n: rng.choice(["thread", "thread", "hidden"]) for n in (1, 2)}
    return schema, tuples, labels


def subtracting_constants(seed: int) -> tuple[str, list[RelationshipTuple], dict[int, str]]:
    """Two fixed roles in granting and excluded positions, including double subtraction.

    The member holds staff through a recursive role edge, and reads thread 1
    directly but never through an editor or child fallback. Staff excludes
    that row in the ordinary read: forcing its excluded occurrence to no
    must be caught even when the granting occurrences are forced to no too.
    The seed varies the remaining grants, aliases and Boolean composition.
    """
    rng = random.Random(seed)
    candidate = rng.choice(
        [
            "(reader + admin->member) + filtered->member",
            "(reader + filtered->member) + admin->member",
            "(reader + roles) & (authenticated + filtered->member)",
        ]
    )
    double = rng.choice(
        [
            "editor - (admin->member - staff->member)",
            "editor - ((admin->member + blocked) - staff->member)",
        ]
    )
    schema = f"""
definition auth/user {{}}
definition auth/group {{ relation member: auth/user }}
definition scope/role {{
    relation direct: auth/user | auth/group#member
    relation includes: scope/role
    permission member = direct + includes->member
}}
definition scope/thread {{
    relation admin: scope/role // rebac:const=admin
    relation staff: scope/role // rebac:const=staff
    relation filtered: scope/role // rebac:const={{"target_id":"staff","filters":{{"label":"open"}}}}
    relation reader: auth/user | auth/group#member | auth/user:*
    relation editor: auth/user | auth/group#member
    relation blocked: auth/user | auth/group#member
    permission roles = admin->member + filtered->member
    permission candidate = {candidate}
    permission read = (candidate - (blocked + staff->member)) + ({double})
}}
definition scope/message {{
    relation thread: scope/thread // rebac:field=thread
    relation direct: auth/user
    permission read = thread->read + direct
}}
definition scope/part {{
    relation message: scope/message // rebac:field=message
    relation direct: auth/user
    permission read = message->read + direct
}}
"""
    tuples = [
        grant("scope/role", "staff", "includes", SubjectRef.of("scope/role", "staff_leaf")),
        grant("scope/role", "staff_leaf", "direct"),
        grant("scope/role", "admin", "includes", SubjectRef.of("scope/role", "admin_leaf")),
        grant("scope/role", "admin_leaf", "direct", ADMIN),
        grant("scope/thread", 1, "reader"),
    ]
    optional = [
        grant("auth/group", "team", "member"),
        grant("scope/thread", 2, "reader", EVERYONE),
        grant("scope/thread", 2, "reader", group("team")),
        grant("scope/thread", 2, "editor"),
        grant("scope/thread", 2, "editor", group("team")),
        grant("scope/thread", 2, "blocked"),
        grant("scope/thread", 1, "blocked", ADMIN),
        *(grant("scope/message", n, "direct") for n in (2, 3)),
        *(grant("scope/part", n, "direct") for n in (2, 3)),
    ]
    tuples.extend(item for item in optional if rng.random() < 0.5)
    return schema, tuples, {1: "open", 2: rng.choice(["open", "closed"])}


def label_threads(labels: dict[int, str]) -> None:
    for pk, label in labels.items():
        ScopeThread._base_manager.filter(pk=pk).update(label=label)


def nested_exclusions(seed: int) -> tuple[str, list[RelationshipTuple], dict[int, str]]:
    """One to four exclusions through aliases and recursive thread/role targets."""
    rng = random.Random(seed)
    expression = "reader_alias & editor_alias"
    for _ in range(seed % 4 + 1):
        expression = f"authenticated - (({expression}) + (blocked & authenticated))"
    schema = f"""
definition auth/user {{}}
definition scope/role {{
    relation direct: auth/user
    relation includes: scope/role
    permission member = direct + includes->member
}}
definition scope/thread {{
    relation parent: scope/thread
    relation reader: auth/user
    relation editor: auth/user
    relation blocked: auth/user
    relation admin: scope/role // rebac:const=admin
    relation staff: scope/role // rebac:const=staff
    permission inherited = (reader + admin->member) + parent->inherited
    permission reader_alias = inherited
    permission editor_alias = editor + staff->member
    permission read = {expression}
}}
definition scope/message {{
    relation thread: scope/thread // rebac:field=thread
    permission read = thread->read
}}
definition scope/part {{
    relation message: scope/message // rebac:field=message
    permission read = message->read
}}
"""
    tuples = [
        grant("scope/thread", 1, "reader"),
        grant("scope/thread", 1, "editor"),
        grant("scope/thread", 2, "parent", SubjectRef.of("scope/thread", "1")),
        grant("scope/role", "staff", "includes", SubjectRef.of("scope/role", "leaf")),
    ]
    candidates = [
        grant("scope/role", "admin", "direct"),
        grant("scope/role", "leaf", "direct", ADMIN),
        grant("scope/thread", 2, "reader"),
        grant("scope/thread", 2, "blocked"),
    ]
    tuples.extend(item for item in candidates if rng.random() < 0.5)
    return schema, tuples, {1: "open", 2: "closed"}


def converging_exclusion(kind: str, depth: int) -> tuple[str, list[RelationshipTuple]]:
    """A bounded recursive upper form with a non-monotone convergence decision.

    The chain ends one step beyond the limit; the isolated row is held by z.
    Removing x, a filtered constant, or the fallback inside an intersection
    can make that chain appear to converge and incorrectly admit the isolated row.
    """
    expression = {
        "profile": "x + z",
        "no": "admin->member + z",
        "filtered-no": "fadmin->member + z",
        "yes": "((admin->member + x) & w) + z",
    }[kind]
    schema = f"""
definition auth/user {{}}
definition org/role {{ relation member: auth/user }}
definition blog/folder {{
    relation sparent: blog/folder
    relation admin: org/role // rebac:const=admin
    relation fadmin: org/role // rebac:const={{"target_id":"admin","filters":{{"kind":"near"}}}}
    relation x: auth/user
    relation w: auth/user
    relation z: auth/user
    permission r = {expression}
    permission base = authenticated - r
    permission p = base + sparent->p
    permission read = authenticated - p
}}
"""
    tuples = [
        grant("blog/folder", n, "sparent", SubjectRef.of("blog/folder", str(n + 1)))
        for n in range(1, depth + 2)
    ]
    tuples.append(grant("blog/folder", depth + 3, "z"))
    if kind in ("profile", "yes"):
        tuples.extend(
            grant("blog/folder", n, relation)
            for n in range(1, depth + 2)
            for relation in ("x", "w")
        )
    else:
        tuples.append(grant("org/role", "admin", "member"))
    return schema, tuples


EVERY_LINK = """
definition auth/user {}
definition auth/group { relation member: auth/user }
definition org/role {
    relation direct: auth/user | auth/group#member
    relation includes: org/role
    permission member = direct + includes->member
}
definition blog/folder {
    relation parent: blog/folder // rebac:field=parent__parent
    relation fviewer: auth/user | auth/group#member
    relation feditor: auth/user | auth/group#member
    relation fowner: auth/user
    relation fgroup: auth/group#member
    relation admin: org/role // rebac:const=admin
    relation staff: org/role // rebac:const=staff
    permission shared = (((fviewer + feditor) + fowner) + fgroup) + (admin->member + staff->member)
    permission tree = shared + parent->tree
    permission record_read = tree + shared
    permission hidden = (authenticated + anonymous) - record_read
}
definition blog/post {
    relation viewer: auth/user | auth/group#member
    relation collections: blog/folder // rebac:field=collections
    permission read = viewer - collections->hidden
    permission granting = viewer & collections->record_read
}
"""


CONVERGING_WITNESS = """
definition auth/user {}
definition org/role { relation member: auth/user }
definition blog/folder {
    relation fviewer: auth/user
    relation admin: org/role // rebac:const=admin
    permission fread = fviewer + admin->member
}
definition blog/post {
    relation folder: blog/folder // rebac:field=folder
    relation sparent: blog/post
    relation x: auth/user
    permission base = x - folder->fread
    permission q = base + sparent->q
    permission read = folder->fread + (authenticated - q)
}
"""


ODD_ROLE_EXCLUSION = """
definition auth/user {}
definition org/role { relation member: auth/user }
definition blog/folder {
    relation viewer: auth/user
    relation v1: auth/user
    relation v2: auth/user
    relation admin: org/role // rebac:const=admin
    permission read = viewer - ((admin->member + v2) & v1)
}
"""


POINT_PROFILE = """
definition auth/user {}
definition auth/group { relation member: auth/user }
definition org/role {
    relation direct: auth/user | auth/group#member
    relation includes: org/role
    permission member = direct + includes->member
}
definition blog/folder {
    relation parent: blog/folder // rebac:field=parent
    relation gparent: blog/folder // rebac:field=parent__parent
    relation sparent: blog/folder
    relation v1: auth/user
    relation v2: auth/user
    relation viewer: auth/user
    relation admin: org/role // rebac:const=admin
    relation staff: org/role // rebac:const=staff
    relation editor: auth/user
    permission rr = (viewer + editor) + sparent->rr
    permission read = rr
}
"""
