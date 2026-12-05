"""Built-ins and set algebra compared with an explicit SpiceDB translation."""

import pytest
from hypothesis import example, given, note

from spec.scenarios.builtins import builtin_world
from spec.scenarios.grammar import binary, ref
from spec.scenarios.library import materialize
from spec.scenarios.strategies import expressions
from spec.surfaces import library
from spec.surfaces.compare import observe
from spec.surfaces.spicedb import BuiltinSpiceDB

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.spicedb,
    pytest.mark.slow,
    pytest.mark.contract(
        "SEM.authenticated-builtin",
        "SEM.anonymous-builtin",
        "SEM.wildcard-under-exclusion",
        "SEM.intersection",
        "SURF.lookup-subjects-equals-check",
        "SURF.queryset-row-equals-check",
    ),
]


@given(
    expression=expressions(
        tuple(ref(name) for name in ("authenticated", "anonymous", "reader", "blocker"))
    )
)
@example(expression=binary("exclusion", ref("authenticated"), ref("reader")))
@example(expression=binary("intersection", ref("authenticated"), ref("reader")))
@example(expression=binary("exclusion", ref("anonymous"), ref("anonymous")))
@example(expression=binary("intersection", ref("anonymous"), ref("authenticated")))
@example(expression=binary("union", ref("anonymous"), ref("authenticated")))
def test_builtin_actors(oracle_channel, expression):
    scenario = builtin_world(expression)
    note(scenario.describe())
    oracle = BuiltinSpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope():
        differences = observe(scenario, oracle)
    assert not differences, "\n".join(differences)
