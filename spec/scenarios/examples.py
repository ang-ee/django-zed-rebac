"""Version-independent explicit examples, including the three original shrunk worlds."""

from spec.scenarios.data import Definition, Fact, Relation, Row, Scenario, Subject
from spec.scenarios.strategies import with_actors

REFLEXIVE = with_actors(
    Scenario(
        definitions=(
            Definition("auth/user", (), ()),
            Definition(
                "spec/doc",
                (
                    Relation(
                        "blocker", ("auth/user", "spec/group#member", "spec/org#member"), field=""
                    ),
                    Relation(
                        "reader", ("auth/user", "spec/group#member", "spec/org#member"), field=""
                    ),
                ),
                (("base", "reader"), ("inspect", "base"), ("read", "base")),
            ),
            Definition(
                "spec/folder",
                (
                    Relation(
                        "blocker", ("auth/user", "spec/group#member", "spec/org#member"), field=""
                    ),
                    Relation(
                        "reader", ("auth/user", "spec/group#member", "spec/org#member"), field=""
                    ),
                ),
                (("base", "reader"), ("inspect", "base"), ("read", "base")),
            ),
            Definition(
                "spec/group", (Relation("member", ("auth/user",), field=""),), (("read", "member"),)
            ),
            Definition(
                "spec/org",
                (Relation("member", ("auth/user", "spec/group#member"), field=""),),
                (("read", "member"),),
            ),
        ),
        rows=(
            Row("spec/folder", "1", None, None),
            Row("spec/doc", "1", None, None),
        ),
        facts=(),
        universe=(
            ("auth/user", ("1",)),
            ("spec/doc", ("1",)),
            ("spec/folder", ("1",)),
            ("spec/group", ("1",)),
            ("spec/org", ("1",)),
        ),
        actors=(),
    )
)

TUPLE_ARROW = with_actors(
    Scenario(
        definitions=(
            Definition("auth/user", (), ()),
            Definition(
                "spec/doc",
                (
                    Relation(
                        "blocker",
                        ("auth/user", "spec/group", "spec/group#member", "spec/org#member"),
                        field="",
                    ),
                    Relation("folder", ("spec/folder",), field="folder"),
                    Relation("link", ("spec/group",), field=""),
                    Relation("parent", ("spec/doc",), field="parent"),
                    Relation(
                        "reader",
                        (
                            "auth/user",
                            "spec/group",
                            "spec/group#member",
                            "spec/org#member",
                            "auth/user:*",
                        ),
                        field="",
                    ),
                ),
                (("base", "reader"), ("inspect", "base"), ("read", "link->read")),
            ),
            Definition(
                "spec/folder",
                (
                    Relation(
                        "blocker", ("auth/user", "spec/group#member", "spec/org#member"), field=""
                    ),
                    Relation("link", ("spec/group",), field=""),
                    Relation("parent", ("spec/folder",), field="parent"),
                    Relation(
                        "reader",
                        ("auth/user", "spec/group#member", "spec/org#member", "auth/user:*"),
                        field="",
                    ),
                ),
                (("base", "reader"), ("inspect", "base"), ("read", "base")),
            ),
            Definition(
                "spec/group", (Relation("member", ("auth/user",), field=""),), (("read", "member"),)
            ),
            Definition(
                "spec/org",
                (Relation("member", ("auth/user", "spec/group#member"), field=""),),
                (("read", "member"),),
            ),
        ),
        rows=(
            Row("spec/folder", "1", None, None),
            Row("spec/doc", "1", None, None),
            Row("spec/doc", "2", None, None),
        ),
        facts=(
            Fact("spec/doc", "1", "link", Subject("spec/group", "1", "")),
            Fact("spec/group", "1", "member", Subject("auth/user", "1", "")),
        ),
        universe=(
            ("auth/user", ("1",)),
            ("spec/doc", ("1", "2")),
            ("spec/folder", ("1",)),
            ("spec/group", ("1",)),
            ("spec/org", ("1",)),
        ),
        actors=(),
    )
)

UNRESTRICTED = with_actors(
    Scenario(
        definitions=(
            Definition("auth/user", (), ()),
            Definition(
                "spec/doc",
                (
                    Relation("blocker", ("auth/user",), field=""),
                    Relation("reader", ("auth/user", "auth/user:*"), field=""),
                ),
                (("base", "reader"), ("inspect", "base"), ("read", "base")),
            ),
            Definition(
                "spec/folder",
                (
                    Relation("blocker", ("auth/user",), field=""),
                    Relation("reader", ("auth/user", "auth/user:*"), field=""),
                ),
                (("base", "reader"), ("inspect", "base"), ("read", "base")),
            ),
            Definition(
                "spec/group",
                (Relation("member", ("auth/user", "auth/user:*"), field=""),),
                (("read", "member"),),
            ),
            Definition(
                "spec/org",
                (Relation("member", ("auth/user", "auth/user:*"), field=""),),
                (("read", "member"),),
            ),
        ),
        rows=(
            Row("spec/folder", "1", None, None),
            Row("spec/doc", "1", None, None),
        ),
        facts=(Fact("spec/group", "1", "member", Subject("auth/user", "*", "")),),
        universe=(
            ("auth/user", ("1",)),
            ("spec/doc", ("1",)),
            ("spec/folder", ("1",)),
            ("spec/group", ("1",)),
            ("spec/org", ("1",)),
        ),
        actors=(),
    )
)


def world(definitions, facts=(), *, rows=None, users=("1", "2")):
    by_type = {definition.name: definition for definition in definitions}
    for type_ in ("auth/user", "spec/group", "spec/org", "spec/folder", "spec/doc"):
        by_type.setdefault(type_, Definition(type_))
    rows = rows or (Row("spec/folder", "1"), Row("spec/doc", "1"))
    ids = {"auth/user": users, "spec/group": ("1",), "spec/org": ("1",)}
    ids.update(
        {
            type_: tuple(row.id for row in rows if row.type == type_)
            for type_ in ("spec/folder", "spec/doc")
        }
    )
    return with_actors(
        Scenario(tuple(by_type.values()), rows, facts, tuple(sorted(ids.items())), ())
    )


WILDCARD_EXCLUSION = world(
    (
        Definition(
            "spec/doc",
            (
                Relation("reader", ("auth/user", "auth/user:*")),
                Relation("blocker", ("auth/user",)),
            ),
            (("read", "(reader - blocker)"),),
        ),
    ),
    (
        Fact("spec/doc", "1", "reader", Subject("auth/user", "*")),
        Fact("spec/doc", "1", "blocker", Subject("auth/user", "1")),
    ),
)

TRANSITIVE_WILDCARD = world(
    (
        Definition(
            "spec/group", (Relation("member", ("auth/user", "auth/user:*")),), (("read", "member"),)
        ),
        Definition(
            "spec/doc", (Relation("reader", ("spec/group#member",)),), (("read", "reader"),)
        ),
    ),
    (
        Fact("spec/group", "1", "member", Subject("auth/user", "*")),
        Fact("spec/doc", "1", "reader", Subject("spec/group", "1", "member")),
    ),
)

# Constant advice is required by the documented check-row-scope eligibility
# contract. This one diagnostic fixture exercises that path; constants remain
# absent from the core generated grammar. Its projection is still independent.
READ_PATHS = world(
    (
        Definition("spec/group", (Relation("member", ("auth/user",)),), (("read", "member"),)),
        Definition("spec/org", (Relation("member", ("auth/user",)),), (("read", "member"),)),
        Definition(
            "spec/folder",
            (
                Relation("reader", ("auth/user",)),
                Relation("admin", ("spec/org",), constant="1"),
            ),
            (("read", "(reader + admin->read)"),),
        ),
        Definition(
            "spec/doc",
            (
                Relation("reader", ("auth/user",)),
                Relation("blocker", ("auth/user",)),
                Relation("folder", ("spec/folder",), field="folder"),
            ),
            (("read", "(reader + folder->read)"), ("nested", "(reader - (blocker - reader))")),
        ),
    ),
    (
        Fact("spec/group", "1", "member", Subject("auth/user", "1")),
        Fact("spec/org", "1", "member", Subject("auth/user", "1")),
        Fact("spec/doc", "2", "reader", Subject("auth/user", "1")),
    ),
    rows=(Row("spec/folder", "1"), Row("spec/doc", "1", folder="1"), Row("spec/doc", "2")),
)
