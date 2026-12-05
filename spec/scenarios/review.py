"""Literal, test-owned review examples; no library parser or metadata."""

from datetime import UTC, datetime

from spec.scenarios.data import Fact, Row, Scenario, Subject

PAST = datetime(2000, 1, 1, tzinfo=UTC)
FUTURE = datetime(2100, 1, 1, tzinfo=UTC)
FLAG = "caveat flag(on bool) { on }\n"


def subject(wire):
    type_, _, tail = wire.partition(":")
    id_, _, relation = tail.partition("#")
    return Subject(type_, id_, relation)


def edge(wire, *, caveat="", context=(), expires_at=None):
    resource, _, actor = wire.partition("@")
    obj, _, relation = resource.partition("#")
    type_, _, id_ = obj.partition(":")
    return Fact(type_, id_, relation, subject(actor), caveat, context, expires_at)


def world(text, facts=(), rows=(), *, projected=()):
    # Backing projection is supplied explicitly, independently of the library.
    class ExplicitWorld(Scenario):
        @property
        def projected_facts(self):
            return tuple(projected)

    return ExplicitWorld(
        (),
        tuple(rows),
        tuple(facts),
        (("auth/user", ("1", "2", "3", "4", "5")),),
        (),
        schema_text="use typechecking\n" + text,
    )


def membership_graph(depth, *, diamond=False):
    text = (
        FLAG
        + """
    definition auth/user {}
    definition spec/group {
        relation member: auth/user with flag | spec/group#member
    }
    """
    )
    facts = []
    width = 2 if diamond else 1
    for level in range(depth - 1):
        for side in range(width):
            for target in range(width):
                facts.append(
                    edge(f"spec/group:{level}-{side}#member@spec/group:{level + 1}-{target}#member")
                )
    for side in range(width):
        facts.append(edge(f"spec/group:{depth - 1}-{side}#member@auth/user:1", caveat="flag"))
    return world(text, facts)


REFLEXIVE = world(
    "use expiration\n"
    + FLAG
    + """
    definition auth/user {}
    definition spec/group {
        relation member: auth/user
        permission view = member
    }
    definition spec/doc {
        relation viewer: spec/group#member with flag
        relation grp: spec/group with flag
        relation live: spec/group with expiration
        permission via_view = grp->view
        permission read = viewer
        permission blocked = viewer - grp->member
        permission both = viewer & grp->member
        permission expired = viewer - live->member
    }
    """,
    [
        edge("spec/doc:1#viewer@spec/group:1#member", caveat="flag"),
        edge("spec/doc:1#grp@spec/group:1", caveat="flag", context=(("on", False),)),
        edge("spec/doc:1#live@spec/group:1", expires_at=PAST),
        edge("spec/doc:2#viewer@spec/group:1#member", caveat="flag", context=(("on", True),)),
        edge("spec/doc:2#grp@spec/group:1", caveat="flag"),
        edge("spec/doc:2#live@spec/group:1", expires_at=FUTURE),
    ],
    [Row("spec/doc", "1"), Row("spec/doc", "2")],
)


BACKINGS = world(
    """
    definition auth/user {}
    definition spec/folder {
        relation member: auth/user
        relation parent: spec/folder // rebac:field=parent
        permission tree = (member + parent->tree)
    }
    definition spec/group {
        relation member: auth/user | spec/group#member | spec/folder#parent
    }
    definition spec/doc {
        relation viewer: spec/folder#member | spec/doc#viewer
        relation fold: spec/folder // rebac:field=folder
        relation fixed: spec/folder // rebac:const=1
        relation grp: spec/group
        permission read = (viewer - fold->member)
        permission constant = (viewer - fixed->member)
        permission tree = fold->tree
        permission seeded = grp->member
    }
    """,
    [
        edge("spec/doc:1#viewer@spec/folder:1#member"),
        edge("spec/doc:2#viewer@spec/doc:1#viewer"),
        edge("spec/doc:1#grp@spec/group:12"),
        edge("spec/doc:2#grp@spec/group:12"),
        edge("spec/group:1#member@spec/folder:2#parent"),
        *(edge(f"spec/group:{i}#member@spec/group:{i - 1}#member") for i in range(2, 13)),
    ],
    [
        Row("spec/folder", "1"),
        Row("spec/folder", "2", parent="1"),
        Row("spec/doc", "1", folder="1"),
        Row("spec/doc", "2", folder="2"),
    ],
    projected=[
        edge("spec/folder:2#parent@spec/folder:1"),
        edge("spec/doc:1#fold@spec/folder:1"),
        edge("spec/doc:2#fold@spec/folder:2"),
        edge("spec/doc:1#fixed@spec/folder:1"),
        edge("spec/doc:2#fixed@spec/folder:1"),
    ],
)


def cross_membership(*, expired=False):
    text = (
        "use expiration\n"
        + FLAG
        + """
    definition auth/user {}
    definition spec/group {
        relation member: auth/user with flag | spec/org#staff | spec/group#admin with expiration
        relation admin: auth/user | spec/group#member
    }
    definition spec/org {
        relation staff: auth/user | spec/group#member
    }
    definition spec/doc {
        relation reader: auth/user:* | auth/user
        relation grp: spec/group
        permission read = grp->member
        permission filtered = (reader - grp->member)
        permission both = (reader & grp->member)
    }
    """
    )
    facts = [
        edge("spec/doc:1#reader@auth/user:*"),
        edge("spec/doc:1#grp@spec/group:0"),
        edge("spec/group:0#member@spec/org:0#staff"),
        edge("spec/org:0#staff@spec/group:1#member"),
    ]
    for i in range(1, 14):
        facts.extend(
            [
                edge(
                    f"spec/group:{i}#member@spec/group:{i}#admin",
                    expires_at=PAST if expired and i == 7 else FUTURE,
                ),
                edge(f"spec/group:{i}#admin@spec/group:{i + 1}#member"),
            ]
        )
    facts.append(edge("spec/group:14#member@auth/user:1", caveat="flag"))
    return world(text, facts, [Row("spec/doc", "1")])
