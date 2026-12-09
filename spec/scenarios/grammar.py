"""Declarative relations and permission graphs, independent of either engine."""

from dataclasses import dataclass

from spec.scenarios.data import Expression, Relation, Subject

SUBJECT_TYPES = ("auth/user", "spec/group", "spec/org")
MODEL_TYPES = ("spec/folder", "spec/doc")
USER = Subject("auth/user", "1")


def ref(name: str) -> Expression:
    return Expression("reference", name)


def arrow(relation: str, target: str) -> Expression:
    return Expression("arrow", f"{relation}->{target}")


def binary(kind: str, left: Expression, right: Expression) -> Expression:
    return Expression(kind, children=(left, right))


@dataclass(frozen=True)
class RelationRule:
    owner: str
    declaration: Relation
    kind: str
    witness: Subject | None = None
    minimum: int = 1


@dataclass(frozen=True)
class Production:
    name: str
    expression: Expression
    observations: tuple[tuple[str, str, bool], ...]
    relations: tuple[RelationRule, ...] = ()


DIRECT = ("auth/user", "spec/group", "spec/org")
BASE_RELATIONS = (
    RelationRule("spec/group", Relation("member", ("auth/user",)), "direct", USER),
    RelationRule(
        "spec/org",
        Relation("member", ("auth/user", "spec/group#member")),
        "subject_set",
        Subject("spec/group", "1", "member"),
    ),
    RelationRule("spec/folder", Relation("reader", DIRECT), "direct", USER),
    RelationRule("spec/doc", Relation("reader", DIRECT), "direct", USER),
)
HELPER = RelationRule("spec/doc", Relation("helper", DIRECT), "direct", USER)
BLOCKER = RelationRule("spec/doc", Relation("blocker", DIRECT), "direct", USER)
PRODUCTIONS = {
    "union": Production(
        "read_union",
        binary("union", ref("base"), ref("helper")),
        (("spec/doc", "base", True), ("spec/doc", "read_union", True)),
        (HELPER,),
    ),
    "intersection": Production(
        "read_intersection",
        binary("intersection", ref("base"), ref("helper")),
        (
            ("spec/doc", "base", True),
            ("spec/doc", "helper", True),
            ("spec/doc", "read_intersection", True),
        ),
        (HELPER,),
    ),
    "exclusion": Production(
        "read_exclusion",
        binary("exclusion", ref("base"), ref("blocker")),
        (
            ("spec/doc", "base", True),
            ("spec/doc", "blocker", True),
            ("spec/doc", "read_exclusion", False),
        ),
        (BLOCKER,),
    ),
    "nested_permission": Production(
        "read_reference",
        ref("base"),
        (("spec/doc", "base", True), ("spec/doc", "read_reference", True)),
    ),
    "tuple_arrow": Production(
        "read_tuple",
        arrow("link", "read"),
        (("spec/group", "read", True), ("spec/doc", "read_tuple", True)),
        (
            RelationRule(
                "spec/doc",
                Relation("link", ("spec/group",)),
                "tuple_arrow",
                Subject("spec/group", "1"),
            ),
        ),
    ),
    "field_arrow": Production(
        "read_field",
        arrow("folder", "read"),
        (("spec/folder", "read", True), ("spec/doc", "read_field", True)),
        (
            RelationRule("spec/doc", Relation("folder", ("spec/folder",), field="folder"), "field"),
            RelationRule("spec/doc", Relation("parent", ("spec/doc",), field="parent"), "field"),
            RelationRule(
                "spec/folder", Relation("parent", ("spec/folder",), field="parent"), "field"
            ),
        ),
    ),
    "subject_set": Production(
        "read_set",
        ref("team"),
        (("spec/org", "read", True), ("spec/doc", "read_set", True)),
        (
            RelationRule(
                "spec/doc",
                Relation("team", ("spec/group#member", "spec/org#member")),
                "subject_set",
                Subject("spec/org", "1", "member"),
            ),
        ),
    ),
    "generic_arrow": Production(
        "read_generic",
        binary("union", arrow("generic_folder", "base"), arrow("generic_doc", "base")),
        (("spec/folder", "base", True), ("spec/doc", "read_generic", True)),
        (
            RelationRule(
                "spec/doc",
                Relation("generic_folder", ("spec/folder",), field="generic_parent"),
                "field",
            ),
            RelationRule(
                "spec/doc", Relation("generic_doc", ("spec/doc",), field="generic_parent"), "field"
            ),
        ),
    ),
    "multi_generic_arrow": Production(
        "read_generic_multi",
        arrow("generic_parent", "base"),
        (("spec/folder", "base", True), ("spec/doc", "read_generic_multi", True)),
        (
            RelationRule(
                "spec/doc",
                Relation(
                    "generic_parent",
                    ("spec/doc", "spec/folder"),
                    field="generic_parent",
                    generic=True,
                ),
                "field",
            ),
        ),
    ),
    "wildcard": Production(
        "read_public",
        ref("public"),
        (("spec/doc", "read_public", True),),
        (
            RelationRule(
                "spec/doc",
                Relation("public", ("auth/user:*",)),
                "wildcard",
                Subject("auth/user", "*"),
            ),
        ),
    ),
}


@dataclass(frozen=True)
class Grammar:
    constructs: tuple[str, ...]
    # Bounded recursion admits back edges here; zero keeps the graph acyclic, targeting
    # only earlier vertices.
    recursion_bound: int = 0

    def references(
        self, vertices: tuple[tuple[str, int], ...], rank: int
    ) -> tuple[Expression, ...]:
        return tuple(
            ref(name)
            for name, target_rank in vertices
            if target_rank < rank or self.recursion_bound > 0
        )

    def rules(self) -> tuple[RelationRule, ...]:
        rules = {(r.owner, r.declaration.name): r for r in BASE_RELATIONS}
        for name in self.constructs:
            for rule in PRODUCTIONS[name].relations:
                rules[rule.owner, rule.declaration.name] = rule
        return tuple(rules[key] for key in sorted(rules))


GRAMMARS = {
    "algebra": Grammar(("union", "intersection", "exclusion", "nested_permission")),
    "subject_sets": Grammar(("subject_set", "nested_permission")),
    "tuple_arrows": Grammar(("tuple_arrow", "nested_permission")),
    "field_arrows": Grammar(("field_arrow", "nested_permission")),
    "generic_arrows": Grammar(("generic_arrow", "nested_permission")),
    "multi_generic_arrows": Grammar(("multi_generic_arrow", "nested_permission")),
    "wildcards": Grammar(("wildcard", "nested_permission")),
    "mixed": Grammar(tuple(PRODUCTIONS)),
}
