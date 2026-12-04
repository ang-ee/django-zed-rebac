"""Small regression worlds for the corrected permission contracts."""

from dataclasses import replace
from itertools import pairwise

from spec.scenarios.data import Definition, Fact, Relation, Subject
from spec.scenarios.examples import world

SET_EXCLUSION = world(
    (
        Definition("spec/group", (Relation("member", ("auth/user",)),), (("read", "member"),)),
        Definition(
            "spec/doc",
            (
                Relation("viewer", ("spec/group#member",)),
                Relation("grp", ("spec/group",)),
            ),
            (("read", "(viewer - grp->member)"),),
        ),
    ),
    (
        Fact("spec/doc", "1", "viewer", Subject("spec/group", "1", "member")),
        Fact("spec/doc", "1", "grp", Subject("spec/group", "1")),
    ),
)

WILDCARD_ALGEBRA = world(
    (
        Definition(
            "spec/doc",
            (
                Relation("public", ("auth/user:*",)),
                Relation("left_blocker", ("auth/user",)),
                Relation("right_blocker", ("auth/user",)),
                Relation("reader", ("auth/user",)),
            ),
            (
                ("read", "((public - left_blocker) & (public - right_blocker))"),
                ("regained", "((public - left_blocker) + reader)"),
                ("finite", "(public & reader)"),
                ("empty", "(public - public)"),
                ("double", "(public - (public - reader))"),
            ),
        ),
    ),
    (
        Fact("spec/doc", "1", "public", Subject("auth/user", "*")),
        Fact("spec/doc", "1", "left_blocker", Subject("auth/user", "1")),
        Fact("spec/doc", "1", "right_blocker", Subject("auth/user", "2")),
        Fact("spec/doc", "1", "reader", Subject("auth/user", "1")),
    ),
    users=("1", "2", "3"),
)

SAME_TYPE_WILDCARD = world(
    (
        Definition(
            "spec/group",
            (
                Relation("public", ("auth/user:*",)),
                Relation("member", ("spec/group#public", "spec/group#member")),
            ),
            (("read", "member"),),
        ),
        Definition("spec/doc", (Relation("grp", ("spec/group",)),), (("read", "grp->member"),)),
    ),
    (
        Fact("spec/group", "1", "member", Subject("spec/group", "2", "member")),
        Fact("spec/group", "2", "member", Subject("spec/group", "3", "public")),
        Fact("spec/group", "3", "public", Subject("auth/user", "*")),
        Fact("spec/doc", "1", "grp", Subject("spec/group", "1")),
    ),
)


def deep_membership(depth, shape):
    """A stored SCC with an external subject-set seed and a disconnected control.

    Both types reuse ids. Multiple internal relation edges are admitted in the
    branching variant; the second edge is live but cannot seed a false grant.
    """
    group, org = "spec/group", "spec/org"
    cross = shape != "one_type"
    group_subjects = ("auth/user", f"{group}#member", f"{org}#staff")
    org_subjects = ("auth/user", f"{group}#member") if cross else ("auth/user",)
    if shape == "multiple_edges":
        org_subjects += (f"{org}#staff",)
    scenario = world(
        (
            Definition(group, (Relation("member", group_subjects),), (("read", "member"),)),
            Definition(org, (Relation("staff", org_subjects),), (("read", "staff"),)),
            Definition(
                "spec/doc",
                (
                    Relation("reader", (f"{group}#member",)),
                    Relation("blocked", (f"{group}#member",)),
                ),
                (("read", "reader"), ("filtered", "(reader - blocked)")),
            ),
        )
    )
    nodes = [(group, "member", str(i)) for i in range(1, depth + 2)]
    if cross:
        nodes = [
            (org, "staff", id_) if i % 2 else (group, "member", id_)
            for i, (_, _, id_) in enumerate(nodes)
        ]
    facts = [
        Fact(type_, id_, relation, Subject(next_type, next_id, next_relation))
        for (type_, relation, id_), (next_type, next_relation, next_id) in pairwise(nodes)
    ]
    type_, relation, id_ = nodes[-1]
    if cross:
        facts.append(Fact(type_, id_, relation, Subject("auth/user", "1")))
    else:
        facts.extend(
            (
                Fact(type_, id_, relation, Subject(org, "1", "staff")),
                Fact(org, "1", "staff", Subject("auth/user", "1")),
            )
        )
    facts.extend(
        (
            Fact("spec/doc", "1", "reader", Subject(group, "1", "member")),
            Fact("spec/doc", "1", "blocked", Subject(group, "unrelated", "member")),
        )
    )
    if shape == "multiple_edges":
        facts.extend(
            (
                Fact(group, "1", "member", Subject(group, "unrelated", "member")),
                Fact(org, "2", "staff", Subject(org, "unrelated", "staff")),
            )
        )
    ids = {
        **dict(scenario.universe),
        group: (*(str(i) for i in range(1, depth + 2)), "unrelated"),
        org: (*(str(i) for i in range(1, depth + 2)), "unrelated"),
    }
    return replace(
        scenario,
        facts=tuple(facts),
        universe=tuple(sorted(ids.items())),
        actors=(
            Subject("auth/user", "1"),
            Subject("auth/user", "2"),
            Subject(group, "1", "member"),
            Subject(type_, id_, relation),
            Subject(group, "unrelated", "member"),
        ),
    )
