"""Measure real public read statements on committed data under this run's settings."""

import hashlib
import json
import re

import pytest
from django.conf import settings
from django.db import connection
from django.test.utils import CaptureQueriesContext

from spec.scenarios.examples import READ_PATHS
from spec.scenarios.grammar import USER
from spec.scenarios.library import materialize
from spec.surfaces import library
from spec.surfaces.compare import capture, observe
from spec.surfaces.spicedb import SpiceDB


@pytest.mark.django_db(transaction=True)
@pytest.mark.spicedb
@pytest.mark.slow
@pytest.mark.contract(
    "CONS.evaluator-caches",
    "CFG.scope-invariant-fresh",
    "CFG.mechanisms-unchanged-data",
    "SEM.const-unfiltered",
    "SURF.queryset-row-equals-check",
)
def test_committed_read_paths(oracle_channel, record_property):
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(READ_PATHS)
    metrics = {}
    differences = []

    def measured(name, function, *args):
        with CaptureQueriesContext(connection) as queries:
            answer = capture(differences, name, function, *args)
        # Normalize changing identities/revision literals, retaining statement
        # structure. These strings are observed, never executed by this suite.
        normalized = [
            re.sub(r"\b\d+\b", "N", re.sub(r"[0-9a-f]{32,64}", "HASH", q["sql"])) for q in queries
        ]
        metrics[name] = {
            "count": len(queries),
            "fingerprints": [hashlib.sha256(s.encode()).hexdigest()[:12] for s in normalized],
        }
        return answer

    with materialize(READ_PATHS), library.observation_scope():
        measured("tuple_first", library.check, USER, "read", "spec/group", "1")
        measured("tuple_repeat", library.check, USER, "read", "spec/group", "1")
        measured("inherited_first", library.check, USER, "read", "spec/doc", "1")
        measured("inherited_repeat", library.check, USER, "read", "spec/doc", "1")
        measured("queryset", library.resources, USER, "read", "spec/doc")
        measured("even_exclusion", library.resources, USER, "nested", "spec/doc")
        differences.extend(observe(READ_PATHS, oracle))
    repeat = metrics["tuple_repeat"]["count"]
    if (repeat == 0) != (settings.SPEC_SCOPE == "request"):
        differences.append(f"Repeated check statements={repeat}, scope={settings.SPEC_SCOPE}")
    record_property("spec.paths", json.dumps(metrics, sort_keys=True))
    assert not differences, "\n".join(differences)
