"""A finite symbolic subject set: concrete identities and wildcard exclusions."""

from dataclasses import dataclass

from spec.scenarios.data import Subject


@dataclass(frozen=True)
class Audience:
    members: frozenset[Subject]
    exclusions: frozenset[Subject] = frozenset()

    def normalized(self):
        # A separately granted concrete identity overrides its wildcard exclusion.
        excluded = self.exclusions - self.members
        members = frozenset(
            subject
            for subject in self.members
            if subject.id == "*"
            or subject.relation
            or Subject(subject.type, "*") not in self.members
        )
        return Audience(members, excluded)

    def for_kind(self, subject_sets: bool):
        return Audience(
            frozenset(s for s in self.members if bool(s.relation) == subject_sets),
            frozenset(s for s in self.exclusions if bool(s.relation) == subject_sets),
        ).normalized()

    def includes(self, actor: Subject) -> bool:
        return actor in self.members or (
            not actor.relation
            and Subject(actor.type, "*") in self.members
            and actor not in self.exclusions
        )

    def describe(self) -> str:
        return f"{sorted(s.wire() for s in self.members)} excluding {sorted(s.wire() for s in self.exclusions)}"
