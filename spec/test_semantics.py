"""One committed world per example; every surface/cell is observed before failure."""

import grpc
import pytest
from hypothesis import Phase, example, given, note, settings
from hypothesis import strategies as st

from spec.scenarios.examples import (
    REFLEXIVE,
    TRANSITIVE_WILDCARD,
    TUPLE_ARROW,
    UNRESTRICTED,
    WILDCARD_EXCLUSION,
)
from spec.scenarios.grammar import GRAMMARS
from spec.scenarios.library import materialize
from spec.scenarios.liveness import label, measure
from spec.scenarios.strategies import scenarios
from spec.surfaces import library
from spec.surfaces.compare import observe
from spec.surfaces.spicedb import SpiceDB

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.spicedb,
    pytest.mark.slow,
    pytest.mark.contract(
        "SEM.direct-relation",
        "SEM.tuple-only-objects",
        "SURF.queryset-row-equals-check",
        "SURF.lookup-subjects-equals-check",
        "SURF.lookup-subjects-definite-only",
        "CFG.vendor-invariant",
        "CFG.binding-invariant",
        "CFG.layout-invariant",
        "CFG.scope-invariant-fresh",
        "CFG.mechanisms-unchanged-data",
    ),
]
SHAPES = [
    pytest.param(
        "algebra",
        marks=pytest.mark.contract(
            "SEM.union", "SEM.intersection", "SEM.exclusion", "SEM.nested-permission"
        ),
    ),
    pytest.param(
        "subject_sets",
        marks=pytest.mark.contract("SEM.subject-set", "SEM.nested-groups", "SEM.nested-permission"),
    ),
    pytest.param(
        "tuple_arrows", marks=pytest.mark.contract("SEM.arrow-stored", "SEM.nested-permission")
    ),
    pytest.param(
        "field_arrows",
        marks=pytest.mark.contract("SEM.field-forward", "SEM.field-null", "SEM.nested-permission"),
    ),
    pytest.param(
        "wildcards",
        marks=pytest.mark.contract(
            "SEM.wildcard-concrete", "SEM.wildcard-type-bound", "SEM.nested-permission"
        ),
    ),
    pytest.param(
        "mixed",
        marks=pytest.mark.contract(
            "SEM.union",
            "SEM.intersection",
            "SEM.exclusion",
            "SEM.nested-permission",
            "SEM.arrow-stored",
            "SEM.field-forward",
            "SEM.subject-set",
            "SEM.wildcard-concrete",
        ),
    ),
]


def assert_world(scenario, channel, *, subject_sets=False):
    note(scenario.describe())
    oracle = SpiceDB(channel)
    oracle.materialize(scenario)
    live = measure(scenario, oracle)
    if scenario.probes:
        label(scenario, live)
    with materialize(scenario), library.observation_scope():
        differences = observe(scenario, oracle, subject_sets=subject_sets)
    if scenario.probes and not live["grant"]:
        differences.append("Generator failed to provide its promised witness grant")
    assert not differences, "\n".join(differences)


@pytest.mark.parametrize("shape", SHAPES)
@given(data=st.data())
def test_plain_actors(shape, oracle_channel, data):
    assert_world(data.draw(scenarios(GRAMMARS[shape]), label="scenario"), oracle_channel)


@pytest.mark.contract("SEM.subject-set-actor-self", "SEM.wildcard-not-subject-set-actor")
@pytest.mark.parametrize("shape", SHAPES)
@given(data=st.data())
def test_subject_set_actors(shape, oracle_channel, data):
    assert_world(
        data.draw(scenarios(GRAMMARS[shape]), label="scenario"), oracle_channel, subject_sets=True
    )


@pytest.mark.contract("SEM.subject-set-actor-self", "SEM.arrow-stored")
@settings(phases=(Phase.explicit,))
@given(scenario=st.none())
@example(scenario=REFLEXIVE)
@example(scenario=TUPLE_ARROW)
def test_saved_subject_sets(oracle_channel, scenario):
    assert_world(scenario, oracle_channel, subject_sets=True)


@pytest.mark.contract("SEM.wildcard-concrete")
@settings(phases=(Phase.explicit,))
@given(scenario=st.none())
@example(scenario=UNRESTRICTED)
def test_unrestricted_wildcard(oracle_channel, scenario):
    assert_world(scenario, oracle_channel)


@pytest.mark.contract("SEM.wildcard-under-exclusion")
@settings(phases=(Phase.explicit,))
@given(scenario=st.none())
@example(scenario=WILDCARD_EXCLUSION)
def test_wildcard_exclusion(oracle_channel, scenario):
    assert_world(scenario, oracle_channel)


@pytest.mark.contract("SCHEMA.spicedb-accepts-same", "SEM.wildcard-through-subject-set")
def test_transitive_wildcard_schema_acceptance(oracle_channel):
    scenario = TRANSITIVE_WILDCARD
    differences = []
    try:
        with materialize(scenario):
            local = True
    except Exception as error:
        local = False
        differences.append(f"Library schema refusal: {type(error).__name__}: {error}")
    remote, reason = True, "accepted"
    try:
        SpiceDB(oracle_channel).materialize(scenario)
    except grpc.RpcError as error:
        remote, reason = False, error.details()
        if (
            error.code() != grpc.StatusCode.FAILED_PRECONDITION
            or "wildcard relations cannot be transitively included" not in reason
        ):
            differences.append(f"Unexpected SpiceDB schema refusal: {error.code()}: {reason}")
    if local != remote:
        differences.append(f"Schema acceptance: library={local}, SpiceDB={remote}: {reason}")
    assert not differences, scenario.describe() + "\n" + "\n".join(differences)
