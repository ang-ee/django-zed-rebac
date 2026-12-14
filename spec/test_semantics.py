"""One committed world per example; every surface/cell is observed before failure."""

import pytest
from hypothesis import Phase, example, given, settings
from hypothesis import strategies as st

from spec.conftest import pr_budget
from spec.scenarios.examples import (
    REFLEXIVE,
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
        "SURF.check-new-equals-persisted",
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
        "generic_arrows",
        marks=pytest.mark.contract("SEM.gfk-relation", "SEM.gfk-target-gone"),
    ),
    pytest.param(
        "multi_generic_arrows",
        marks=pytest.mark.contract("SEM.gfk-relation", "SEM.gfk-target-gone", "SEM.gfk-multi-type"),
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
    oracle = SpiceDB(channel)
    oracle.materialize(scenario)
    live = measure(scenario, oracle)
    if scenario.probes:
        label(scenario, live)
    with materialize(scenario), library.observation_scope():
        differences = observe(scenario, oracle, subject_sets=subject_sets)
        if scenario.probes:
            # The core graph is acyclic; no subject has the candidate's identity.
            # Its top-level tuples are uncaveated. Overlaying our own facts
            # therefore asks the same question about a not-yet-persisted row.
            from rebac import SubjectRef, check_new
            from spec.surfaces.compare import compare

            facts = (*scenario.facts, *scenario.projected_facts)
            proposed = {}
            for fact in facts:
                if (fact.type, fact.id) == ("spec/doc", "1"):
                    proposed.setdefault(fact.relation, []).append(
                        SubjectRef.of(fact.subject.type, fact.subject.id, fact.subject.relation)
                    )
            for actor in scenario.audience(subject_sets):
                result = check_new(
                    subject=SubjectRef.of(actor.type, actor.id, actor.relation),
                    resource_type="spec/doc",
                    action="read",
                    relationships=proposed,
                )
                compare(
                    differences,
                    f"preflight @{actor.wire()}",
                    (result.result.value, tuple(sorted(result.conditional_on))),
                    oracle.decision(actor, "read", "spec/doc", "1"),
                )
    if scenario.probes and not live["grant"]:
        differences.append("Generator failed to provide its promised witness grant")
    assert not differences, scenario.describe() + "\n" + "\n".join(differences)


@pytest.mark.parametrize("shape", SHAPES)
def test_plain_actors(shape, oracle_channel):
    @pr_budget(
        {
            "algebra": 121,
            "tuple_arrows": 166,
            "field_arrows": 204,
            "generic_arrows": 202,
            "multi_generic_arrows": 228,
            "mixed": 351,
            "subject_sets": 108,
            "wildcards": 122,
        }.get(shape, 0)
    )
    @given(data=st.data())
    def sample(data):
        assert_world(data.draw(scenarios(GRAMMARS[shape]), label="scenario"), oracle_channel)

    sample()


@pytest.mark.contract("SEM.subject-set-actor-self", "SEM.wildcard-not-subject-set-actor")
@pytest.mark.parametrize("shape", SHAPES)
def test_subject_set_actors(shape, oracle_channel):
    @pr_budget(
        {
            "mixed": 319,
            "algebra": 129,
            "wildcards": 101,
            "subject_sets": 136,
            "field_arrows": 104,
            "tuple_arrows": 85,
            "generic_arrows": 96,
            "multi_generic_arrows": 86,
        }.get(shape, 0)
    )
    @given(data=st.data())
    def sample(data):
        assert_world(
            data.draw(scenarios(GRAMMARS[shape]), label="scenario"),
            oracle_channel,
            subject_sets=True,
        )

    sample()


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


@pytest.fixture
def language_runtime():
    # Compile one caveat via the public API before Hypothesis starts tracking
    # process state: cel-python initializes its recursion limit on first use.
    from spec.scenarios.review import edge, world

    warmup = world(
        """
        caveat warm(on bool) { on }
        definition auth/user {}
        definition spec/doc {
            relation reader: auth/user with warm
            permission read = reader
        }
        """,
        [edge("spec/doc:1#reader@auth/user:1", caveat="warm")],
    )
    from spec.scenarios.language import USER

    with materialize(warmup):
        assert library.decision(USER, "read", "spec/doc", "1", {"on": True}) == (
            "HAS_PERMISSION",
            (),
        )


LANGUAGE_CONTRACTS = {
    "caveats": (
        "SEM.caveat-true",
        "SEM.caveat-false",
        "SEM.caveat-missing-conditional",
        "SEM.caveat-partial-context",
        "SEM.caveat-pinned-precedence",
        "SEM.caveat-union",
        "SEM.caveat-intersection",
        "SEM.caveat-exclusion",
        "SEM.caveat-through-hops",
    ),
    "expiration": ("SEM.expiration-absent", "SEM.expiration-future", "SEM.expiring-exclusion"),
    "nested_groups": ("SEM.nested-groups", "SEM.subject-set-actor-self"),
    "cross_groups": ("SEM.nested-groups", "SEM.subject-set"),
    "tuple_recursion": ("SEM.recursion-stored-arrow", "SEM.recursion-outside-operators"),
    "field_recursion": ("SEM.recursion-self-fk", "SEM.recursion-outside-operators"),
    "constants": ("SEM.const-unfiltered", "SEM.const-every-row"),
    "builtins": ("SEM.authenticated-builtin", "SEM.anonymous-builtin"),
    "pinned": ("SEM.roles-linking-tuple", "DIV.pinned-id-subject"),
}
LANGUAGE_SHAPES = [
    pytest.param(name, marks=pytest.mark.contract(*contracts))
    for name, contracts in LANGUAGE_CONTRACTS.items()
]


@pytest.mark.parametrize("shape", LANGUAGE_SHAPES)
def test_permission_language(shape, oracle_channel, language_runtime):
    from hypothesis import note

    from rebac import app_settings
    from spec.scenarios.language import language_cases
    from spec.surfaces.compare import capture, compare

    @pr_budget(197 if shape == "caveats" else 0)
    @given(data=st.data())
    def sample(data):
        case = data.draw(
            language_cases(shape, depth_bound=min(app_settings.REBAC_DEPTH_LIMIT, 3)),
            label="language",
        )
        note(case.describe())
        oracle = SpiceDB(oracle_channel)
        oracle.materialize(case.remote)
        differences = []
        with materialize(case.local), library.observation_scope():
            for cell in case.cells:
                label = repr(cell)
                actual = capture(differences, "local " + label, library.decision, *cell.arguments())
                expected = capture(
                    differences, "SpiceDB " + label, oracle.decision, *cell.arguments(remote=True)
                )
                # SpiceDB may repeat a missing name once per CEL occurrence.
                # Missing context is a set of parameter names, not a multiset.
                if isinstance(actual, tuple):
                    actual = actual[0], tuple(sorted(set(actual[1])))
                if isinstance(expected, tuple):
                    expected = expected[0], tuple(sorted(set(expected[1])))
                compare(differences, label, actual, expected)
        assert not differences, case.describe() + "\n" + "\n".join(differences)

    sample()
