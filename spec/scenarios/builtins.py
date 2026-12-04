"""An exact plain-actor translation of the library's documented built-ins.

SpiceDB has no built-in terms. Authenticated becomes a wildcard relation for
all declared non-anonymous types; anonymous becomes one concrete singleton.
Qualified actors and noncanonical anonymous ids are outside this translation.
No library parser, emitter, or permission evaluator participates.
"""

from dataclasses import replace

from spec.scenarios.data import Definition, Expression, Fact, Relation, Row, Scenario, Subject
from spec.scenarios.grammar import ref

ANONYMOUS = Subject("auth/anonymous", "*")
SPICE_ANONYMOUS = Subject("auth/anonymous", "singleton")
BUILTINS = {"anonymous": "spec_anonymous", "authenticated": "spec_authenticated"}


def builtin_world(expression):
    return Scenario(
        definitions=(
            Definition("auth/user"),
            Definition("auth/anonymous"),
            Definition("spec/group"),
            Definition("spec/org"),
            Definition("spec/folder"),
            Definition(
                "spec/doc",
                (Relation("reader", ("auth/user",)), Relation("blocker", ("auth/user",))),
                (
                    ("read", expression),
                    ("signed_in", ref("authenticated")),
                    ("guest", ref("anonymous")),
                ),
            ),
        ),
        rows=(Row("spec/doc", "1"), Row("spec/doc", "2")),
        facts=(
            Fact("spec/doc", "1", "reader", Subject("auth/user", "1")),
            Fact("spec/doc", "1", "blocker", Subject("auth/user", "2")),
        ),
        universe=(
            ("auth/user", ("1", "2", "3")),
            ("auth/anonymous", ("*",)),
            ("spec/group", ("1",)),
            ("spec/org", ("1",)),
            ("spec/folder", ()),
            ("spec/doc", ("1", "2")),
        ),
        actors=(
            ANONYMOUS,
            *(Subject("auth/user", str(i)) for i in (1, 2, 3)),
            Subject("spec/group", "1"),
            Subject("spec/org", "1"),
        ),
    )


def translated(scenario):
    def expression(expr):
        assert isinstance(expr, Expression)
        return replace(
            expr,
            name=BUILTINS.get(expr.name, expr.name),
            children=tuple(expression(child) for child in expr.children),
        )

    types = tuple(sorted(d.name for d in scenario.definitions if d.name != ANONYMOUS.type))
    definitions, facts = [], list(scenario.facts)
    for definition in scenario.definitions:
        if not definition.permissions:
            definitions.append(definition)
            continue
        definitions.append(
            replace(
                definition,
                relations=(
                    *definition.relations,
                    Relation(BUILTINS["authenticated"], tuple(f"{type_}:*" for type_ in types)),
                    Relation(BUILTINS["anonymous"], (ANONYMOUS.type,)),
                ),
                permissions=tuple(
                    (name, expression(expr)) for name, expr in definition.permissions
                ),
            )
        )
        for id_ in scenario.ids(definition.name):
            facts.append(Fact(definition.name, id_, BUILTINS["anonymous"], SPICE_ANONYMOUS))
            facts.extend(
                Fact(definition.name, id_, BUILTINS["authenticated"], Subject(type_, "*"))
                for type_ in types
            )
    return replace(scenario, definitions=tuple(definitions), facts=tuple(facts))
