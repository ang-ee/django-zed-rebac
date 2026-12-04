"""An independent sample must keep every construct live in at least 30% of worlds."""

import json
from collections import Counter

import pytest
from hypothesis import Phase, given, note, settings

from spec.scenarios.grammar import GRAMMARS
from spec.scenarios.liveness import label, measure
from spec.scenarios.strategies import scenarios
from spec.surfaces.spicedb import SpiceDB
from spec.test_semantics import SHAPES

pytestmark = [pytest.mark.spicedb, pytest.mark.slow]


@pytest.mark.contract("SEM.direct-relation", "SCHEMA.spicedb-accepts-same")
@pytest.mark.parametrize("shape", SHAPES)
def test_construct_liveness(shape, oracle_channel, record_property):
    hits = Counter()
    count = 0

    # Separate from semantic failures: a known library bug cannot stop sampling.
    # One Hypothesis example is still one world, with its own bearer token.
    @settings(phases=(Phase.generate,), database=None)
    @given(scenario=scenarios(GRAMMARS[shape]))
    def sample(scenario):
        nonlocal count
        note(scenario.describe())
        oracle = SpiceDB(oracle_channel)
        oracle.materialize(scenario)
        live = measure(scenario, oracle)
        label(scenario, live)
        count += 1
        hits.update(name for name, active in live.items() if active)

    sample()
    required = ("grant", *GRAMMARS[shape].constructs)
    rates = {name: hits[name] / count if count else 0 for name in required}
    record_property(
        "spec.liveness", json.dumps({"examples": count, "rates": rates}, sort_keys=True)
    )
    failures = [
        f"{name}: {hits[name]}/{count} ({rates[name]:.1%})"
        for name in required
        if rates[name] < 0.30
    ]
    assert count and not failures, "Insufficient live constructs:\n" + "\n".join(failures)
