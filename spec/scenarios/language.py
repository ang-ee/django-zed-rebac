"""Generated permission-language worlds, with independent wire projections.

The observations are inputs, not an evaluator. Only SpiceDB decides their
answers. Witnesses require contrasting answers so a construct cannot count as
live merely because its name occurs in an unused expression.
"""

import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from hypothesis import strategies as st

from spec.scenarios.builtins import ANONYMOUS, SPICE_ANONYMOUS, builtin_world, translated
from spec.scenarios.data import Caveat, Definition, Fact, Relation, Row, Scenario, Subject
from spec.scenarios.grammar import binary, ref
from spec.scenarios.strategies import expressions

PAST = datetime(2000, 1, 1, tzinfo=UTC)
FUTURE = datetime(2100, 1, 1, tzinfo=UTC)
HAS = ("HAS_PERMISSION", ())
NO = ("NO_PERMISSION", ())
USER = Subject("auth/user", "1")
STRANGER = Subject("auth/user", "2")


@dataclass(frozen=True)
class Cell:
    type: str
    id: str
    permission: str
    actor: Subject = USER
    context: dict | None = None

    def arguments(self, *, remote=False):
        actor = SPICE_ANONYMOUS if remote and self.actor == ANONYMOUS else self.actor
        return actor, self.permission, self.type, self.id, self.context


@dataclass(frozen=True)
class Witness:
    name: str
    cells: tuple[tuple[Cell, tuple[str, tuple[str, ...]]], ...]


@dataclass(frozen=True)
class LanguageCase:
    local: Scenario
    remote: Scenario
    cells: tuple[Cell, ...]
    witnesses: tuple[Witness, ...]

    def __repr__(self):
        # Hypothesis also prints describe() as a note. Avoid repeating every cell
        # and both complete worlds in its dataclass argument representation.
        return f"LanguageCase(facts={len(self.local.facts)}, cells={len(self.cells)})"

    def describe(self):
        contexts = sorted({json.dumps(cell.context, sort_keys=True) for cell in self.cells})
        return (
            self.local.describe()
            + "\nOracle schema:\n"
            + self.remote.zed
            + "\nRequest contexts:\n"
            + "\n".join(contexts)
        )


def world(definitions, facts=(), rows=(), *, caveats=(), expiration=False, actors=(USER, STRANGER)):
    ids = {d.name: set() for d in definitions}
    ids.setdefault("auth/user", set()).update(("1", "2", "3", "4"))
    for fact in facts:
        ids[fact.type].add(fact.id)
        ids[fact.subject.type].add(fact.subject.id)
    for row in rows:
        ids[row.type].add(row.id)
    for actor in actors:
        ids[actor.type].add(actor.id)
    return Scenario(
        tuple(definitions),
        tuple(rows),
        tuple(facts),
        tuple((type_, tuple(sorted(values))) for type_, values in sorted(ids.items())),
        tuple(actors),
        caveats=tuple(caveats),
        expiration=expiration,
    )


def permission_cells(scenario, *, contexts=(None,), types=None):
    return tuple(
        Cell(d.name, id_, name, actor, context)
        for d in scenario.definitions
        if types is None or d.name in types
        for name, _ in d.permissions
        for id_ in scenario.ids(d.name)
        for actor in scenario.actors
        for context in contexts
    )


def unpinned(scenario):
    """Erase pins in our declarations, never parse or render with the library."""

    def allowed(value):
        term, separator, modifier = value.partition(" with ")
        object_, marker, relation = term.partition("#")
        type_, colon, id_ = object_.partition(":")
        object_ = object_ if colon and id_ == "*" else type_
        return object_ + (marker + relation if marker else "") + separator + modifier

    return replace(
        scenario,
        definitions=tuple(
            replace(
                d,
                relations=tuple(
                    replace(r, subjects=tuple(allowed(s) for s in r.subjects)) for r in d.relations
                ),
            )
            for d in scenario.definitions
        ),
    )


LABELS = {
    "caveats": (
        "caveat_int",
        "caveat_bool",
        "caveat_string",
        "caveat_list",
        "caveat_map",
        "caveat_timestamp",
        "context_none",
        "context_partial",
        "context_full",
        "context_pinned",
        "caveat_hop",
    ),
    "expiration": ("expiration_past", "expiration_future", "expiration_exclusion"),
    "nested_groups": ("nested_groups_same_type",),
    "cross_groups": ("nested_groups_cross_type",),
    "tuple_recursion": ("recursive_tuple_arrow",),
    "field_recursion": ("recursive_self_fk",),
    "constants": ("constant_backing",),
    "builtins": ("authenticated", "anonymous"),
    "pinned": ("pinned_id", "pinned_subject_set"),
}


@st.composite
def language_cases(draw, shape, *, depth_bound=3):
    if shape == "caveats":
        number = draw(st.integers(1, 4))
        text = draw(st.sampled_from(("red", "green", "blue")))
        parameters = (
            ("number", "int"),
            ("limit", "int"),
            ("enabled", "bool"),
            ("text", "string"),
            ("labels", "list<string>"),
            ("attrs", "map<string>"),
            ("instant", "timestamp"),
        )
        caveat = Caveat(
            "policy",
            parameters,
            'number >= limit && enabled && text == "' + text + '" && text in labels '
            '&& attrs["role"] == text && instant >= timestamp("2020-01-01T00:00:00Z")',
        )
        full = dict(
            number=number,
            limit=number,
            enabled=True,
            text=text,
            labels=[text],
            attrs={"role": text},
            instant="2030-01-01T00:00:00Z",
        )
        false_values = {
            "caveat_int": ("number", number - 1),
            "caveat_bool": ("enabled", False),
            "caveat_string": ("text", "absent"),
            "caveat_list": ("labels", []),
            "caveat_map": ("attrs", {"role": "absent"}),
            "caveat_timestamp": ("instant", "2010-01-01T00:00:00Z"),
        }
        partial = {"number": number, "limit": number}
        pinned_names = draw(st.sets(st.sampled_from(tuple(full)), min_size=1, max_size=3))
        pinned = tuple((name, full[name]) for name in sorted(pinned_names))
        contexts = (
            None,
            partial,
            full,
            *({**full, key: value} for key, value in false_values.values()),
        )
        expression = draw(expressions(tuple(ref(n) for n in ("conditional", "reader", "blocked"))))
        scenario = world(
            (
                Definition("auth/user"),
                Definition(
                    "spec/group",
                    (Relation("member", ("auth/user with policy",)),),
                    (("read", ref("member")),),
                ),
                Definition(
                    "spec/doc",
                    (
                        Relation("conditional", ("auth/user with policy",)),
                        Relation("pinned", ("auth/user with policy",)),
                        Relation("partial_pin", ("auth/user with policy",)),
                        Relation("link", ("spec/group",)),
                        Relation("reader", ("auth/user",)),
                        Relation("blocked", ("auth/user",)),
                    ),
                    (
                        ("read", ref("conditional")),
                        ("fixed", ref("pinned")),
                        ("partially_fixed", ref("partial_pin")),
                        ("via", ref("link->read")),
                        ("composed", expression),
                        ("both", binary("intersection", ref("conditional"), ref("reader"))),
                        ("minus", binary("exclusion", ref("reader"), ref("conditional"))),
                        ("either", binary("union", ref("conditional"), ref("reader"))),
                    ),
                ),
            ),
            (
                Fact("spec/doc", "1", "conditional", USER, "policy"),
                Fact("spec/doc", "1", "pinned", USER, "policy", (("enabled", True),)),
                Fact("spec/doc", "2", "pinned", USER, "policy", (("enabled", False),)),
                Fact("spec/doc", "1", "partial_pin", USER, "policy", pinned),
                Fact("spec/doc", "1", "link", Subject("spec/group", "1")),
                Fact("spec/group", "1", "member", USER, "policy"),
                Fact("spec/doc", "1", "reader", USER),
                Fact("spec/doc", "2", "blocked", STRANGER),
            ),
            (Row("spec/doc", "1"), Row("spec/doc", "2")),
            caveats=(caveat,),
        )
        positive = Cell("spec/doc", "1", "read", context=full)
        witnesses = [
            Witness(
                label,
                (
                    (positive, HAS),
                    (Cell("spec/doc", "1", "read", context={**full, key: value}), NO),
                ),
            )
            for label, (key, value) in false_values.items()
        ]
        missing = tuple(sorted(name for name, _ in parameters))
        witnesses += [
            Witness(
                "context_none",
                ((Cell("spec/doc", "1", "read"), ("CONDITIONAL_PERMISSION", missing)),),
            ),
            Witness(
                "context_partial",
                (
                    (
                        Cell("spec/doc", "1", "read", context=partial),
                        ("CONDITIONAL_PERMISSION", tuple(n for n in missing if n not in partial)),
                    ),
                ),
            ),
            Witness("context_full", ((positive, HAS),)),
            Witness(
                "context_pinned",
                (
                    (Cell("spec/doc", "1", "fixed", context={**full, "enabled": False}), HAS),
                    (Cell("spec/doc", "2", "fixed", context=full), NO),
                ),
            ),
            Witness(
                "caveat_hop",
                (
                    (Cell("spec/doc", "1", "via", context=full), HAS),
                    (Cell("spec/doc", "1", "via"), ("CONDITIONAL_PERMISSION", missing)),
                ),
            ),
        ]
        return LanguageCase(
            scenario, scenario, permission_cells(scenario, contexts=contexts), tuple(witnesses)
        )

    if shape == "expiration":
        offsets = draw(st.permutations((PAST, FUTURE, None)))
        facts = [
            Fact("spec/doc", str(i), "temporary", USER, expires_at=instant)
            for i, instant in enumerate(offsets, 1)
        ]
        facts += [Fact("spec/doc", str(i), "reader", USER) for i in range(1, 4)]
        scenario = world(
            (
                Definition("auth/user"),
                Definition(
                    "spec/doc",
                    (
                        Relation("temporary", ("auth/user with expiration", "auth/user")),
                        Relation("reader", ("auth/user",)),
                    ),
                    (
                        ("read", ref("temporary")),
                        ("minus", binary("exclusion", ref("reader"), ref("temporary"))),
                        ("composed", draw(expressions((ref("reader"), ref("temporary"))))),
                    ),
                ),
            ),
            facts,
            [Row("spec/doc", str(i)) for i in range(1, 4)],
            expiration=True,
        )
        expired, future = str(offsets.index(PAST) + 1), str(offsets.index(FUTURE) + 1)
        return LanguageCase(
            scenario,
            scenario,
            permission_cells(scenario),
            (
                Witness("expiration_past", ((Cell("spec/doc", expired, "read"), NO),)),
                Witness("expiration_future", ((Cell("spec/doc", future, "read"), HAS),)),
                Witness(
                    "expiration_exclusion",
                    (
                        (Cell("spec/doc", expired, "minus"), HAS),
                        (Cell("spec/doc", future, "minus"), NO),
                    ),
                ),
            ),
        )

    if shape in {"nested_groups", "cross_groups"}:
        depth = draw(st.integers(2, max(2, min(depth_bound, 4))))
        cross = shape == "cross_groups"
        group_types = ("spec/group", "spec/org") if cross else ("spec/group",)
        facts = []
        definitions = [Definition("auth/user")]
        for index, type_ in enumerate(group_types):
            next_type = group_types[(index + 1) % len(group_types)]
            definitions.append(
                Definition(
                    type_,
                    (Relation("member", ("auth/user", next_type + "#member")),),
                    (("read", ref("member")),),
                )
            )
        for index in range(depth):
            type_ = group_types[index % len(group_types)]
            member = (
                USER
                if index == depth - 1
                else Subject(group_types[(index + 1) % len(group_types)], str(index + 2), "member")
            )
            facts.append(Fact(type_, str(index + 1), "member", member))
        definitions.append(
            Definition(
                "spec/doc", (Relation("team", ("spec/group#member",)),), (("read", ref("team")),)
            )
        )
        facts.append(Fact("spec/doc", "1", "team", Subject("spec/group", "1", "member")))
        actors = (
            USER,
            STRANGER,
            Subject(group_types[-1 if cross and depth % 2 == 0 else 0], str(depth), "member"),
        )
        scenario = world(definitions, facts, (Row("spec/doc", "1"),), actors=actors)
        return LanguageCase(
            scenario,
            scenario,
            permission_cells(scenario),
            (
                Witness(
                    LABELS[shape][0],
                    (
                        (Cell("spec/doc", "1", "read"), HAS),
                        (Cell("spec/doc", "1", "read", STRANGER), NO),
                    ),
                ),
            ),
        )

    if shape in {"tuple_recursion", "field_recursion"}:
        depth = draw(st.integers(1, max(1, min(depth_bound, 3))))
        field = shape == "field_recursion"
        type_ = "spec/folder" if field else "spec/doc"
        ids = tuple(str(i) for i in range(1, depth + 2))
        rows = tuple(
            Row(type_, id_, str(int(id_) - 1) if field and id_ != "1" else None) for id_ in ids
        )
        facts = [Fact(type_, "1", "reader", USER)]
        if not field:
            facts += [
                Fact(type_, id_, "parent", Subject(type_, str(int(id_) - 1))) for id_ in ids[1:]
            ]
        facts += [Fact(type_, id_, "allowed", USER) for id_ in ids]
        facts += [Fact(type_, id_, "blocked", Subject("auth/user", "3")) for id_ in ids]
        body = binary("union", ref("reader"), ref("parent->read"))
        outside = draw(st.sampled_from(("plain", "intersection", "exclusion")))
        if outside != "plain":
            body = binary(outside, body, ref("allowed" if outside == "intersection" else "blocked"))
        scenario = world(
            (
                Definition("auth/user"),
                Definition(
                    type_,
                    (
                        Relation("reader", ("auth/user",)),
                        Relation("parent", (type_,), field="parent" if field else ""),
                        Relation("allowed", ("auth/user",)),
                        Relation("blocked", ("auth/user",)),
                    ),
                    (("read", body), ("direct", ref("reader"))),
                ),
            ),
            facts,
            rows,
        )
        return LanguageCase(
            scenario,
            scenario,
            permission_cells(scenario),
            (
                Witness(
                    LABELS[shape][0],
                    (
                        (Cell(type_, ids[-1], "read"), HAS),
                        (Cell(type_, ids[-1], "direct"), NO),
                        (Cell(type_, ids[-1], "read", STRANGER), NO),
                    ),
                ),
            ),
        )

    if shape == "constants":
        fixed = str(draw(st.integers(1, 3)))
        scenario = world(
            (
                Definition("auth/user"),
                Definition("spec/group", (Relation("member", ("auth/user",)),)),
                Definition(
                    "spec/doc",
                    (
                        Relation("fixed", ("spec/group",), constant=fixed),
                        Relation("reader", ("auth/user",)),
                    ),
                    (
                        ("constant", ref("fixed->member")),
                        ("read", draw(expressions((ref("fixed->member"), ref("reader"))))),
                    ),
                ),
            ),
            (Fact("spec/group", fixed, "member", USER), Fact("spec/doc", "1", "reader", STRANGER)),
            (Row("spec/doc", "1"), Row("spec/doc", "2")),
        )
        return LanguageCase(
            scenario,
            scenario,
            permission_cells(scenario),
            (
                Witness(
                    "constant_backing",
                    (
                        (Cell("spec/doc", "2", "constant"), HAS),
                        (Cell("spec/doc", "2", "constant", STRANGER), NO),
                    ),
                ),
            ),
        )

    if shape == "builtins":
        scenario = builtin_world(
            draw(
                expressions(
                    tuple(ref(n) for n in ("authenticated", "anonymous", "reader", "blocker"))
                )
            )
        )
        return LanguageCase(
            scenario,
            translated(scenario),
            permission_cells(scenario),
            (
                Witness(
                    "authenticated",
                    (
                        (Cell("spec/doc", "2", "signed_in"), HAS),
                        (Cell("spec/doc", "2", "signed_in", ANONYMOUS), NO),
                    ),
                ),
                Witness(
                    "anonymous",
                    (
                        (Cell("spec/doc", "2", "guest", ANONYMOUS), HAS),
                        (Cell("spec/doc", "2", "guest"), NO),
                    ),
                ),
            ),
        )

    assert shape == "pinned", shape
    pin = draw(st.sampled_from(("alice", "bob", "carol")))
    actor = Subject("spec/person", pin)
    other = Subject("spec/person", "outsider")
    scenario = world(
        (
            Definition("auth/user"),
            Definition("spec/person"),
            Definition("spec/group", (Relation("member", ("spec/person",)),)),
            Definition(
                "spec/doc",
                (
                    Relation("direct", ("spec/person:" + pin,)),
                    Relation("team", (f"spec/group:{pin}#member",)),
                ),
                (
                    ("direct_read", ref("direct")),
                    ("team_read", ref("team")),
                    ("read", draw(expressions((ref("direct"), ref("team"))))),
                ),
            ),
        ),
        (
            Fact("spec/doc", "1", "direct", actor),
            Fact("spec/doc", "1", "team", Subject("spec/group", pin, "member")),
            Fact("spec/group", pin, "member", actor),
        ),
        (Row("spec/doc", "1"),),
        actors=(actor, other),
    )
    return LanguageCase(
        scenario,
        unpinned(scenario),
        permission_cells(scenario),
        tuple(
            Witness(
                label,
                (
                    (Cell("spec/doc", "1", action, actor), HAS),
                    (Cell("spec/doc", "1", action, other), NO),
                ),
            )
            for label, action in (("pinned_id", "direct_read"), ("pinned_subject_set", "team_read"))
        ),
    )
