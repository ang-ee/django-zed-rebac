"""Acyclic schemas and finite worlds, generated without parsing any Zed."""

from hypothesis import strategies as st

from spec.scenarios.data import Definition, Fact, Relation, Row, Scenario, Subject

SHAPES = ("algebra", "subject_sets", "tuple_arrows", "field_arrows", "wildcards", "mixed")
MODEL_TYPES = ("spec/folder", "spec/doc")
SUBJECT_TYPES = ("auth/user", "spec/group", "spec/org")


def expressions(leaves: tuple[str, ...]):
    """The AST is constructed here; every binary node has explicit parentheses."""
    return st.recursive(
        st.sampled_from(leaves),
        lambda children: st.tuples(children, st.sampled_from(("+", "&", "-")), children).map(
            lambda parts: f"({parts[0]} {parts[1]} {parts[2]})"
        ),
        max_leaves=5,
    )


@st.composite
def scenarios(draw, shape: str):
    """Shapes are semantic subjects, not run-level mechanism parametrizations.

    Each type has ordered permission stages: base -> read -> inspect. Self
    arrows only target an earlier stage; cross-type arrows only point to an
    earlier type. Subject sets form group -> user and org -> group -> user.
    Thus no schema recursion, even if the rows could otherwise form a cycle.
    """
    sets = shape in {"subject_sets", "mixed"}
    tuples = shape in {"tuple_arrows", "mixed"}
    fields = shape in {"field_arrows", "mixed"}
    wildcards = shape in {"wildcards", "mixed"}
    universe = tuple(
        (name, tuple(str(i) for i in range(1, draw(st.integers(1, 2)) + 1)))
        for name in (*SUBJECT_TYPES, *MODEL_TYPES)
    )
    ids = dict(universe)
    # SpiceDB refuses a wildcard transitively included through a subject set.
    # Mixed policies put wildcards directly on reader; their membership chains
    # remain concrete. The standalone wildcard family can use member wildcards.
    member_types = ("auth/user", "auth/user:*") if wildcards and not sets else ("auth/user",)
    definitions = [
        Definition("auth/user"),
        Definition("spec/group", (Relation("member", member_types),), (("read", "member"),)),
        Definition(
            "spec/org",
            (Relation("member", (*member_types, "spec/group#member") if sets else member_types),),
            (("read", "member"),),
        ),
    ]
    for resource_type in MODEL_TYPES:
        extras = draw(st.sets(st.sampled_from(("spec/group", "spec/org")), max_size=2))
        subjects = ("auth/user", *sorted(extras))
        if sets:
            subjects += ("spec/group#member", "spec/org#member")
        relations = [
            Relation("reader", (*subjects, "auth/user:*") if wildcards else subjects),
            Relation("blocker", subjects),
        ]
        base = draw(expressions(("reader", "blocker")))
        read_leaves = ["base", "reader", "blocker"]
        inspect_leaves = [*read_leaves, "read"]
        if tuples:
            target = draw(st.sampled_from(("spec/group", "spec/org")))
            relations.append(Relation("link", (target,)))
            read_leaves.append("link->read")
        if fields:
            relations.append(Relation("parent", (resource_type,), field="parent"))
            read_leaves.append("parent->base")
            inspect_leaves.append("parent->read")
            if resource_type == "spec/doc":
                relations.append(Relation("folder", ("spec/folder",), field="folder"))
                read_leaves.append("folder->read")
                inspect_leaves.append("folder->inspect")
        # Always exercise the family's defining construct, while both sides
        # of it and the nested inspection permission remain shrinkable.
        left = draw(expressions(tuple(read_leaves)))
        if shape == "algebra":
            read = f"(({left} + reader) & (base - blocker))"
        elif shape == "tuple_arrows":
            read = f"({left} + link->read)"
        elif shape == "field_arrows":
            read = f"({left} + {read_leaves[-1]})"
        else:
            read = left
        inspect = draw(expressions(tuple((*inspect_leaves, *read_leaves))))
        definitions.append(
            Definition(
                resource_type,
                tuple(relations),
                (("base", base), ("read", read), ("inspect", inspect)),
            )
        )

    rows = []
    for resource_type in MODEL_TYPES:
        for index, id_ in enumerate(ids[resource_type]):
            # Non-null parents always exist and precede their children.
            parent = draw(st.sampled_from((None, *ids[resource_type][:index])))
            folder = (
                draw(st.sampled_from((None, *ids["spec/folder"])))
                if resource_type == "spec/doc"
                else None
            )
            rows.append(Row(resource_type, id_, parent, folder))

    candidates = []
    for definition in definitions:
        for relation in definition.relations:
            if relation.field:
                continue
            for allowed in relation.subjects:
                # Decode only the generator's own small declaration vocabulary.
                subject_type, _, suffix = allowed.partition("#")
                wildcard = subject_type.endswith(":*")
                subject_type = subject_type.removesuffix(":*")
                subject_ids = ("*",) if wildcard else ids[subject_type]
                for resource_id in ids[definition.name]:
                    candidates.extend(
                        Fact(
                            definition.name,
                            resource_id,
                            relation.name,
                            Subject(subject_type, sid, suffix),
                        )
                        for sid in subject_ids
                    )
    facts = draw(st.sets(st.sampled_from(candidates), max_size=16))
    if shape == "wildcards":
        # Every wildcard example has one, including the smallest counterexample.
        facts.add(draw(st.sampled_from([fact for fact in candidates if fact.subject.id == "*"])))
    actors = [Subject(type_, id_) for type_ in SUBJECT_TYPES for id_ in ids[type_]]
    if sets:
        actors.extend(
            Subject(type_, id_, "member")
            for type_ in ("spec/group", "spec/org")
            for id_ in ids[type_]
        )
    return Scenario(
        tuple(definitions), tuple(rows), tuple(sorted(facts)), universe, tuple(sorted(actors))
    )
