"""Independent oracle-only liveness sampling survives semantic failures."""

import json
from collections import Counter

import pytest
from hypothesis import Phase, event, given, note, settings, target

from rebac import app_settings
from spec.scenarios.language import LABELS, language_cases
from spec.surfaces.spicedb import SpiceDB
from spec.test_semantics import LANGUAGE_SHAPES

pytestmark = [pytest.mark.spicedb, pytest.mark.slow]


@pytest.mark.contract("SCHEMA.spicedb-accepts-same")
@pytest.mark.parametrize("shape", LANGUAGE_SHAPES)
def test_language_liveness(shape, oracle_channel, record_property):
    count, hits = 0, Counter()

    @settings(phases=(Phase.generate,), database=None)
    @given(case=language_cases(shape, depth_bound=min(app_settings.REBAC_DEPTH_LIMIT, 3)))
    def sample(case):
        nonlocal count
        note(case.describe())
        oracle = SpiceDB(oracle_channel)
        oracle.materialize(case.remote)
        for witness in case.witnesses:
            answers = [oracle.decision(*cell.arguments(remote=True)) for cell, _ in witness.cells]
            live = all(
                (answer[0], tuple(sorted(set(answer[1])))) == expected
                for answer, (_, expected) in zip(answers, witness.cells, strict=True)
            )
            event(f"live:{witness.name}={live}")
            hits[witness.name] += live
        target(len(case.local.facts), label="language facts")
        count += 1

    sample()
    rates = {name: hits[name] / count if count else 0 for name in LABELS[shape]}
    record_property(
        "spec.language_liveness", json.dumps({"examples": count, "rates": rates}, sort_keys=True)
    )
    assert count and all(rate >= 0.30 for rate in rates.values()), rates
