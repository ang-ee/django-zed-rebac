"""Observe a whole world before asserting: one wrong cell cannot hide another."""

from dataclasses import dataclass

from spec.scenarios.grammar import SUBJECT_TYPES
from spec.scenarios.library import MODELS
from spec.surfaces import library
from spec.surfaces.audience import Audience


@dataclass(frozen=True)
class FailedObservation:
    message: str


def capture(differences, label, function, *args):
    try:
        return function(*args)
    except Exception as error:
        message = f"{label}: raised {type(error).__name__}: {error}"
        differences.append(message)
        return FailedObservation(message)


def describe(value):
    if isinstance(value, Audience):
        return value.describe()
    if isinstance(value, set):
        return repr(sorted(value))
    return repr(value)


def compare(differences, label, observed, expected):
    if not isinstance(observed, FailedObservation) and not isinstance(expected, FailedObservation):
        if observed != expected:
            differences.append(
                f"{label}: observed={describe(observed)}, expected={describe(expected)}"
            )


def oracle_audience(oracle, scenario, permission, type_, id_, subject_type, subject_sets):
    members, excluded, wildcards = set(), set(), set()
    for relation in scenario.subject_relations(subject_type):
        if bool(relation) != subject_sets:
            continue
        answer = oracle.subjects(permission, type_, id_, subject_type, relation)
        members.update(answer.members)
        excluded.update(answer.exclusions)
        wildcards.update(answer.wildcards)
    return Audience(frozenset(members), frozenset(excluded), frozenset(wildcards)).normalized()


def local_audience(permission, type_, id_, subject_type, subject_sets):
    answer = library.subjects(permission, type_, id_, subject_type)
    return answer.for_kind(subject_sets)


def observe(scenario, oracle, *, subject_sets=False):
    differences = []
    actors = scenario.audience(subject_sets)
    local_checks, oracle_checks = {}, {}
    # All checks, then all list reads, then all subject lookups. Exceptions are
    # recorded as failing cells too; there is no early assertion in this sweep.
    for definition in scenario.definitions:
        type_ = definition.name
        for permission, _ in definition.permissions:
            for id_ in scenario.ids(type_):
                for actor in actors:
                    key = (type_, id_, permission, actor)
                    label = f"check {type_}:{id_}#{permission} @{actor.wire()}"
                    local_checks[key] = capture(
                        differences, f"local {label}", library.check, actor, permission, type_, id_
                    )
                    oracle_checks[key] = capture(
                        differences, f"SpiceDB {label}", oracle.check, actor, permission, type_, id_
                    )
                    compare(differences, label, local_checks[key], oracle_checks[key])

    for definition in scenario.definitions:
        type_ = definition.name
        for permission, _ in definition.permissions:
            if type_ in MODELS:
                for actor in actors:
                    label = f"queryset {type_}#{permission} @{actor.wire()}"
                    local = capture(
                        differences, f"local {label}", library.resources, actor, permission, type_
                    )
                    remote = capture(
                        differences, f"SpiceDB {label}", oracle.resources, actor, permission, type_
                    )
                    compare(differences, label, local, remote)
                    for name, checks, listed in (
                        ("local", local_checks, local),
                        ("SpiceDB", oracle_checks, remote),
                    ):
                        cells = {
                            id_: checks[type_, id_, permission, actor]
                            for id_ in scenario.ids(type_)
                        }
                        if all(isinstance(answer, bool) for answer in cells.values()):
                            compare(
                                differences,
                                f"{name} list/check agreement {label}",
                                listed,
                                {id_ for id_, answer in cells.items() if answer},
                            )
            for id_ in scenario.ids(type_):
                for subject_type in sorted(
                    set(SUBJECT_TYPES) | {actor.type for actor in scenario.actors}
                ):
                    label = f"subjects {type_}:{id_}#{permission} -> {subject_type} (sets={subject_sets})"
                    local = capture(
                        differences,
                        f"local {label}",
                        local_audience,
                        permission,
                        type_,
                        id_,
                        subject_type,
                        subject_sets,
                    )
                    remote = capture(
                        differences,
                        f"SpiceDB {label}",
                        oracle_audience,
                        oracle,
                        scenario,
                        permission,
                        type_,
                        id_,
                        subject_type,
                        subject_sets,
                    )
                    compare(differences, label, local, remote)
                    for name, checks, audience in (
                        ("local", local_checks, local),
                        ("SpiceDB", oracle_checks, remote),
                    ):
                        if isinstance(audience, FailedObservation):
                            continue
                        candidates = [actor for actor in actors if actor.type == subject_type]
                        cells = {
                            actor: checks[type_, id_, permission, actor] for actor in candidates
                        }
                        if all(isinstance(answer, bool) for answer in cells.values()):
                            compare(
                                differences,
                                f"{name} subjects/check agreement {label}",
                                {actor.wire() for actor in candidates if audience.includes(actor)},
                                {actor.wire() for actor, answer in cells.items() if answer},
                            )
    return differences
