"""Small independent worlds for the documented divergence contracts."""

from spec.scenarios.data import Definition, Fact, Relation, Row, Subject
from spec.scenarios.grammar import binary, ref
from spec.scenarios.language import USER, world


def recursive_chain(depth, *, field=False, cycle=False):
    type_ = "spec/folder" if field else "spec/doc"
    ids = tuple(str(i) for i in range(1, depth + 2))
    facts = [Fact(type_, "1", "reader", USER)]
    rows = []
    for index, id_ in enumerate(ids):
        parent = ids[index - 1] if index else ids[-1] if cycle else None
        rows.append(Row(type_, id_, parent if field else None))
        if parent and not field:
            facts.append(Fact(type_, id_, "parent", Subject(type_, parent)))
    return world(
        (
            Definition("auth/user"),
            Definition(
                type_,
                (
                    Relation("reader", ("auth/user",)),
                    Relation("parent", (type_,), field="parent" if field else ""),
                ),
                (("read", binary("union", ref("reader"), ref("parent->read"))),),
            ),
        ),
        facts,
        rows,
    )


BASIC = """
definition auth/user {}
definition spec/doc {
    relation reader: auth/user
    relation blocked: auth/user
    permission read = reader
}
"""
FLAG = """
caveat flag(on bool) { on }
definition auth/user {}
definition spec/doc {
    relation reader: auth/user with flag
    permission read = reader
}
"""
