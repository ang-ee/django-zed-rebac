"""Scenario values shared by the two materializers; no rebac imports or parser."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime


@dataclass(frozen=True, order=True)
class Subject:
    type: str
    id: str
    relation: str = ""

    def wire(self) -> str:
        return f"{self.type}:{self.id}" + (f"#{self.relation}" if self.relation else "")


@dataclass(frozen=True, order=True)
class Fact:
    type: str
    id: str
    relation: str
    subject: Subject
    caveat: str = ""
    context: tuple[tuple[str, object], ...] = ()
    expires_at: datetime | None = None

    def wire(self) -> str:
        return (
            f"{self.type}:{self.id}#{self.relation}@{self.subject.wire()}"
            + (f"[{self.caveat}{dict(self.context)}]" if self.caveat else "")
            + (f"[expiration:{self.expires_at.isoformat()}]" if self.expires_at else "")
        )


@dataclass(frozen=True)
class Relation:
    name: str
    subjects: tuple[str, ...]
    field: str = ""
    constant: str = ""
    generic: bool = False
    filters: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Expression:
    """Our grammar's AST; it is neither parsed nor evaluated by library code."""

    kind: str
    name: str = ""
    children: tuple[Expression, ...] = ()

    def __str__(self) -> str:
        if self.kind in {"reference", "arrow"}:
            return self.name
        operator = {"union": "+", "intersection": "&", "exclusion": "-"}[self.kind]
        return f"({self.children[0]} {operator} {self.children[1]})"

    def size(self) -> int:
        return 1 + sum(child.size() for child in self.children)


@dataclass(frozen=True)
class Definition:
    name: str
    relations: tuple[Relation, ...] = ()
    permissions: tuple[tuple[str, str | Expression], ...] = ()


@dataclass(frozen=True)
class Row:
    type: str
    id: str
    parent: str | None = None
    folder: str | None = None
    generic_parent: Subject | None = None


@dataclass(frozen=True)
class Probe:
    """SpiceDB must observe these verdicts for a construct to count as live."""

    construct: str
    cells: tuple[tuple[str, str, str, Subject, bool], ...]


@dataclass(frozen=True)
class Caveat:
    name: str
    parameters: tuple[tuple[str, str], ...]
    expression: str


@dataclass(frozen=True)
class Scenario:
    definitions: tuple[Definition, ...]
    rows: tuple[Row, ...]
    facts: tuple[Fact, ...]
    # Includes unreferenced subjects and resources: negative answers matter.
    universe: tuple[tuple[str, tuple[str, ...]], ...]
    actors: tuple[Subject, ...]
    probes: tuple[Probe, ...] = ()
    schema_text: str = ""  # Literal schemas for explicit adversarial examples.
    caveats: tuple[Caveat, ...] = ()
    expiration: bool = False

    @property
    def zed(self) -> str:
        if self.schema_text:
            return self.schema_text
        lines = [
            "use typechecking",
            "// @rebac_package: spec",
            "// @rebac_package_version: 1.0.0",
            "// @rebac_schema_revision: 1",
        ]
        if self.expiration:
            lines.insert(0, "use expiration")
        for caveat in sorted(self.caveats, key=lambda c: c.name):
            parameters = ", ".join(f"{name} {type_}" for name, type_ in caveat.parameters)
            lines.append(f"caveat {caveat.name}({parameters}) {{ {caveat.expression} }}")
        for definition in sorted(self.definitions, key=lambda d: d.name):
            lines.append(f"definition {definition.name} {{")
            for relation in sorted(definition.relations, key=lambda r: r.name):
                backing = f" // rebac:field={relation.field}" if relation.field else ""
                if relation.generic or relation.filters:
                    options = {"path": relation.field}
                    if relation.generic:
                        options["generic"] = True
                    if relation.filters:
                        options["filters"] = dict(relation.filters)
                    backing = " // rebac:field=" + json.dumps(options, sort_keys=True)
                if relation.constant:
                    backing = f" // rebac:const={relation.constant}"
                lines.append(
                    f"    relation {relation.name}: {' | '.join(relation.subjects)}{backing}"
                )
            for name, expression in sorted(definition.permissions):
                lines.append(f"    permission {name} = {expression}")
            lines.append("}")
        return "\n".join(lines) + "\n"

    def ids(self, resource_type: str) -> tuple[str, ...]:
        return dict(self.universe)[resource_type]

    @property
    def subjects(self) -> tuple[Subject, ...]:
        return tuple(
            sorted({*self.actors, *(f.subject for f in (*self.facts, *self.projected_facts))})
        )

    def subject_relations(self, subject_type: str) -> tuple[str, ...]:
        """Allowed subject-set shapes come from declarations, never fact presence."""
        return tuple(
            sorted(
                {""}
                | {
                    relation.name
                    for definition in self.definitions
                    if definition.name == subject_type
                    for relation in definition.relations
                }
                | {
                    name
                    for definition in self.definitions
                    if definition.name == subject_type
                    for name, _ in definition.permissions
                }
                | {
                    allowed.partition("#")[2]
                    for definition in self.definitions
                    for relation in definition.relations
                    for allowed in relation.subjects
                    if allowed.partition("#")[0] == subject_type
                }
            )
        )

    def audience(self, subject_sets: bool) -> tuple[Subject, ...]:
        return tuple(actor for actor in self.actors if bool(actor.relation) == subject_sets)

    @property
    def projected_facts(self) -> tuple[Fact, ...]:
        """Project only our own row values and declarations, never library metadata."""
        rows = {(row.type, row.id): row for row in self.rows}
        projected = []
        for definition in self.definitions:
            for id_ in self.ids(definition.name):
                row = rows.get((definition.name, id_))
                for relation in definition.relations:
                    if relation.field == "generic_parent":
                        target = row.generic_parent if row else None
                        if (
                            target is not None
                            and target.type in relation.subjects
                            and (target.type, target.id) in rows
                            and all(
                                name == "label" and value == f"doc-{id_}"
                                for name, value in relation.filters
                            )
                        ):
                            projected.append(Fact(definition.name, id_, relation.name, target))
                        continue
                    target = relation.constant or (
                        getattr(row, relation.field) if relation.field and row else None
                    )
                    if target is not None:
                        type_, _, suffix = relation.subjects[0].partition("#")
                        projected.append(
                            Fact(
                                definition.name,
                                id_,
                                relation.name,
                                Subject(type_.partition(":")[0], target, suffix),
                            )
                        )
        return tuple(sorted(projected))

    def describe(self) -> str:
        values = {
            "rows": [asdict(row) for row in self.rows],
            "facts": [fact.wire() for fact in self.facts],
            "projected_facts": [fact.wire() for fact in self.projected_facts],
            "universe": dict(self.universe),
            "actors": [actor.wire() for actor in self.actors],
        }
        return self.zed + "\n" + json.dumps(values, sort_keys=True, indent=2) + "\n"
