"""Draw populations and live facts before the permission expression choices."""

from dataclasses import replace

from hypothesis import strategies as st

from spec.scenarios.data import Definition, Fact, Probe, Row, Scenario, Subject
from spec.scenarios.grammar import (
    MODEL_TYPES,
    PRODUCTIONS,
    SUBJECT_TYPES,
    USER,
    Grammar,
    arrow,
    binary,
    ref,
)


def expressions(leaves):
    return st.recursive(
        st.sampled_from(leaves),
        lambda children: st.builds(
            binary,
            st.sampled_from(("union", "intersection", "exclusion")),
            children,
            children,
        ),
        max_leaves=3,
    )


def subjects_for(allowed: str, ids: dict[str, tuple[str, ...]]) -> tuple[Subject, ...]:
    type_, _, suffix = allowed.partition("#")
    wildcard = type_.endswith(":*")
    type_ = type_.removesuffix(":*")
    return tuple(Subject(type_, id_, suffix) for id_ in (("*",) if wildcard else ids[type_]))


def with_actors(scenario: Scenario) -> Scenario:
    actors = tuple(
        Subject(type_, id_, relation)
        for type_ in SUBJECT_TYPES
        for id_ in scenario.ids(type_)
        for relation in scenario.subject_relations(type_)
    )
    return replace(scenario, actors=tuple(sorted(actors)))


@st.composite
def scenarios(draw, grammar: Grammar):
    universe = tuple(
        (type_, tuple(str(i) for i in range(1, draw(st.integers(1, 5)) + 1)))
        for type_ in (*SUBJECT_TYPES, *MODEL_TYPES)
    )
    ids = dict(universe)
    rules = grammar.rules()
    facts = set()
    for rule in rules:
        if rule.kind == "field":
            continue
        candidates = tuple(
            Fact(rule.owner, id_, rule.declaration.name, subject)
            for id_ in ids[rule.owner]
            for allowed in rule.declaration.subjects
            for subject in subjects_for(allowed, ids)
        )
        facts.update(
            draw(
                st.sets(
                    st.sampled_from(candidates),
                    min_size=rule.minimum,
                    max_size=min(3, len(candidates)),
                )
            )
        )
        if rule.witness is not None:
            facts.add(Fact(rule.owner, "1", rule.declaration.name, rule.witness))

    rows = []
    for type_ in MODEL_TYPES:
        for index, id_ in enumerate(ids[type_]):
            parent = draw(st.sampled_from((None, *ids[type_][:index])))
            folder = (
                draw(st.sampled_from((None, *ids["spec/folder"]))) if type_ == "spec/doc" else None
            )
            if (type_, id_) == ("spec/doc", "1") and any(
                rule.owner == type_ and rule.declaration.field == "folder" for rule in rules
            ):
                folder = "1"
            generic_parent = None
            if type_ == "spec/doc" and {"generic_arrow", "multi_generic_arrow"}.intersection(
                grammar.constructs
            ):
                generic_parent = draw(
                    st.sampled_from(
                        (
                            None,
                            Subject("auth/user", "1"),
                            Subject("spec/folder", "99"),
                            *(Subject("spec/folder", value) for value in ids["spec/folder"]),
                            *(Subject("spec/doc", value) for value in ids[type_][:index]),
                        )
                    )
                )
                if id_ == "1":
                    generic_parent = Subject("spec/folder", "1")
            rows.append(Row(type_, id_, parent, folder, generic_parent))

    selected = tuple(PRODUCTIONS[name] for name in grammar.constructs)
    vertices = (
        ("base", 0),
        *((p.name, i + 1) for i, p in enumerate(selected)),
        ("read", 100),
        ("inspect", 101),
    )
    permissions = {
        "auth/user": (),
        "spec/group": (("read", ref("member")),),
        "spec/org": (("read", ref("member")),),
        "spec/folder": (("base", ref("reader")), ("read", ref("base"))),
    }
    extra = ()
    if any(rule.owner == "spec/doc" and rule.declaration.field == "parent" for rule in rules):
        extra = (arrow("parent", "base"),)
        permissions["spec/folder"] += (("inherited", arrow("parent", "base")),)
    read = draw(expressions((*grammar.references(vertices, 100), *extra)))
    inspect = draw(expressions((*grammar.references(vertices, 101), *extra)))
    permissions["spec/doc"] = (
        ("base", ref("reader")),
        *((p.name, p.expression) for p in selected),
        ("read", read),
        ("inspect", inspect),
    )
    definitions = tuple(
        Definition(
            type_, tuple(r.declaration for r in rules if r.owner == type_), permissions[type_]
        )
        for type_ in (*SUBJECT_TYPES, *MODEL_TYPES)
    )
    probes = (
        Probe("grant", (("spec/doc", "1", "base", USER, True),)),
        *(
            Probe(
                name,
                tuple(
                    (type_, "1", permission, USER, expected)
                    for type_, permission, expected in PRODUCTIONS[name].observations
                ),
            )
            for name in grammar.constructs
        ),
    )
    return with_actors(
        Scenario(definitions, tuple(rows), tuple(sorted(facts)), universe, (), probes)
    )
