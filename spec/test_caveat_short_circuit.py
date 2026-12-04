"""A shrinking two-parameter reduction of the generated partial-context failure."""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from spec.scenarios.language import USER
from spec.scenarios.library import materialize
from spec.scenarios.review import edge, world
from spec.surfaces import library
from spec.surfaces.spicedb import SpiceDB
from spec.test_semantics import language_runtime  # noqa: F401 -- public-API CEL warmup fixture

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.spicedb,
    pytest.mark.slow,
    pytest.mark.contract("SEM.caveat-partial-context", "SEM.caveat-pinned-precedence"),
]


@pytest.mark.usefixtures("language_runtime")
@given(operator=st.sampled_from(("&&", "||")), value=st.booleans(), pinned=st.booleans())
def test_partial_context_short_circuit(oracle_channel, operator, value, pinned):
    scenario = world(
        f"""
    caveat condition(a bool, b bool) {{ a {operator} b }}
    definition auth/user {{}}
    definition spec/doc {{
        relation reader: auth/user with condition
        permission read = reader
    }}
    """,
        [
            edge(
                "spec/doc:1#reader@auth/user:1",
                caveat="condition",
                context=(("a", value),) if pinned else (),
            )
        ],
    )
    context = None if pinned else {"a": value}
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    expected = oracle.decision(USER, "read", "spec/doc", "1", context)
    with materialize(scenario), library.observation_scope():
        actual = library.decision(USER, "read", "spec/doc", "1", context)
    assert actual == expected, (operator, value, pinned, context, actual, expected)
