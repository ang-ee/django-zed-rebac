"""Scenario values shared by the two materializers; no rebac imports or parser."""

import json
from dataclasses import asdict, dataclass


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

    def wire(self) -> str:
        return f"{self.type}:{self.id}#{self.relation}@{self.subject.wire()}"


@dataclass(frozen=True)
class Relation:
    name: str
    subjects: tuple[str, ...]
    field: str = ""


@dataclass(frozen=True)
class Definition:
    name: str
    relations: tuple[Relation, ...] = ()
    permissions: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Row:
    type: str
    id: str
    parent: str | None = None
    folder: str | None = None


@dataclass(frozen=True)
class Scenario:
    definitions: tuple[Definition, ...]
    rows: tuple[Row, ...]
    facts: tuple[Fact, ...]
    # Includes unreferenced subjects and resources: negative answers matter.
    universe: tuple[tuple[str, tuple[str, ...]], ...]
    actors: tuple[Subject, ...]

    @property
    def zed(self) -> str:
        lines = [
            "use typechecking",
            "// @rebac_package: spec",
            "// @rebac_package_version: 1.0.0",
            "// @rebac_schema_revision: 1",
        ]
        for definition in sorted(self.definitions, key=lambda d: d.name):
            lines.append(f"definition {definition.name} {{")
            for relation in sorted(definition.relations, key=lambda r: r.name):
                backing = f" // rebac:field={relation.field}" if relation.field else ""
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
        return tuple(sorted({*self.actors, *(fact.subject for fact in self.facts)}))

    @property
    def projected_facts(self) -> tuple[Fact, ...]:
        """Project only our own row values and declarations, never library metadata."""
        definitions = {definition.name: definition for definition in self.definitions}
        projected = []
        for row in self.rows:
            for relation in definitions[row.type].relations:
                if relation.field and (target := getattr(row, relation.field)) is not None:
                    projected.append(
                        Fact(row.type, row.id, relation.name, Subject(relation.subjects[0], target))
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
