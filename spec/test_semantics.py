"""Every generated world's public answers must equal the external oracle."""

import pytest
from hypothesis import given, note
from hypothesis import strategies as st

from spec.scenarios.library import MODELS, materialize
from spec.scenarios.strategies import SUBJECT_TYPES, scenarios
from spec.surfaces import library
from spec.surfaces.spicedb import SpiceDB

pytestmark = [pytest.mark.django_db, pytest.mark.spicedb, pytest.mark.slow]
SHAPES = [
    pytest.param("algebra", marks=pytest.mark.contract("SEM-4")),
    pytest.param("subject_sets", marks=pytest.mark.contract("SEM-4", "SEM-5")),
    pytest.param("tuple_arrows", marks=pytest.mark.contract("SEM-4", "SEM-5")),
    pytest.param("field_arrows", marks=pytest.mark.contract("SEM-4", "SEM-6")),
    pytest.param("wildcards", marks=pytest.mark.contract("SEM-4", "SEM-7")),
    pytest.param("mixed", marks=pytest.mark.contract("SEM-4", "SEM-5", "SEM-6", "SEM-7")),
]


def world(data, shape, channel):
    scenario = data.draw(scenarios(shape), label="scenario")
    note(scenario.describe())
    oracle = SpiceDB(channel)
    oracle.materialize(scenario)
    return scenario, oracle


@pytest.mark.contract("SEM-1")
@pytest.mark.parametrize("shape", SHAPES)
@given(data=st.data())
def test_single_check(shape, oracle_channel, data):
    scenario, oracle = world(data, shape, oracle_channel)
    with materialize(scenario), library.observation_scope():
        for definition in scenario.definitions:
            for permission, _ in definition.permissions:
                for resource_id in scenario.ids(definition.name):
                    for actor in scenario.actors:
                        expected = oracle.check(actor, permission, definition.name, resource_id)
                        observed = library.check(actor, permission, definition.name, resource_id)
                        assert observed == expected, (
                            f"CheckPermission {definition.name}:{resource_id}#{permission} "
                            f"@{actor.wire()}: library={observed}, SpiceDB={expected}"
                        )


@pytest.mark.contract("SEM-2")
@pytest.mark.parametrize("shape", SHAPES)
@given(data=st.data())
def test_queryset_read(shape, oracle_channel, data):
    scenario, oracle = world(data, shape, oracle_channel)
    with materialize(scenario), library.observation_scope():
        for definition in scenario.definitions:
            if definition.name not in MODELS:
                continue
            for permission, _ in definition.permissions:
                for actor in scenario.actors:
                    expected = oracle.resources(actor, permission, definition.name)
                    observed = library.resources(actor, permission, definition.name)
                    assert observed == expected, (
                        f"LookupResources {definition.name}#{permission} @{actor.wire()}: "
                        f"library={sorted(observed)}, SpiceDB={sorted(expected)}"
                    )


@pytest.mark.contract("SEM-3")
@pytest.mark.parametrize("shape", SHAPES)
@given(data=st.data())
def test_subject_lookup(shape, oracle_channel, data):
    scenario, oracle = world(data, shape, oracle_channel)
    with materialize(scenario), library.observation_scope():
        for definition in scenario.definitions:
            for permission, _ in definition.permissions:
                for resource_id in scenario.ids(definition.name):
                    for subject_type in SUBJECT_TYPES:
                        expected, wildcard = set(), None
                        # The local API filters only by type. SpiceDB additionally
                        # filters by subject relation (default: concrete), so ask
                        # for every subject shape in this scenario's universe.
                        relations = {""} | {
                            subject.relation
                            for subject in scenario.subjects
                            if subject.type == subject_type
                        }
                        for relation in sorted(relations):
                            definite, excluded = oracle.subjects(
                                permission, definition.name, resource_id, subject_type, relation
                            )
                            expected.update(definite)
                            if excluded is not None:
                                assert wildcard is None
                                wildcard = excluded
                        observed = library.subjects(
                            permission, definition.name, resource_id, subject_type
                        )
                        cell = f"{definition.name}:{resource_id}#{permission} -> {subject_type}"
                        assert wildcard is None and all(s.id != "*" for s in observed), (
                            f"UNDOCUMENTED wildcard LookupSubjects representation for {cell}: "
                            f"library={sorted(s.wire() for s in observed)}, "
                            f"SpiceDB concrete={sorted(s.wire() for s in expected)}, "
                            f"wildcard exclusions={None if wildcard is None else sorted(s.wire() for s in wildcard)}. "
                            "ARCHITECTURE.md does not specify how Iterable[SubjectRef] represents "
                            "wildcards/exclusions. This is a contract gap, not an assumed semantic difference."
                        )
                        assert observed == expected, (
                            f"LookupSubjects {cell}: library={sorted(s.wire() for s in observed)}, "
                            f"SpiceDB={sorted(s.wire() for s in expected)}"
                        )
