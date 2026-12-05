"""Finite subjects and wildcard classes; a singleton named '*' stays concrete."""

from dataclasses import dataclass

from spec.scenarios.data import Subject


@dataclass(frozen=True)
class Audience:
    members: frozenset[Subject] = frozenset()
    exclusions: frozenset[Subject] = frozenset()
    wildcards: frozenset[str] = frozenset()

    def normalized(self):
        # A separately granted concrete identity overrides its wildcard exclusion.
        excluded = self.exclusions - self.members
        members = frozenset(
            subject
            for subject in self.members
            if subject.relation or subject.type not in self.wildcards
        )
        return Audience(members, excluded, self.wildcards)

    def for_kind(self, subject_sets: bool):
        return Audience(
            frozenset(s for s in self.members if bool(s.relation) == subject_sets),
            frozenset(s for s in self.exclusions if bool(s.relation) == subject_sets),
            frozenset() if subject_sets else self.wildcards,
        ).normalized()

    def includes(self, actor: Subject) -> bool:
        return actor in self.members or (
            not actor.relation and actor.type in self.wildcards and actor not in self.exclusions
        )

    def describe(self) -> str:
        return (
            f"{sorted(s.wire() for s in self.members)}; wildcards={sorted(self.wildcards)} "
            f"excluding {sorted(s.wire() for s in self.exclusions)}"
        )
