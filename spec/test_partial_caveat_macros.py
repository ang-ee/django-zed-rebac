"""Partial evaluation must retain CEL macro short-circuiting and input names."""

import pytest

from spec.test_partial_caveat_surfaces import test_partial_context_all_surfaces as assert_partial

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.spicedb,
    pytest.mark.slow,
    pytest.mark.contract("SEM.caveat-partial-context", "SEM.caveat-residual-deterministic"),
]


@pytest.mark.parametrize(
    "parameters,expression,provided",
    [
        pytest.param("a bool, b bool", "([1, 2].all(x, a)) || b", {"b": False}, id="all-missing"),
        pytest.param(
            "a bool, b bool", "([1, 2].exists(x, a)) && b", {"b": True}, id="exists-missing"
        ),
        pytest.param("a bool, b bool", "[a, b].exists(x, x)", {"a": True}, id="exists-decisive"),
        pytest.param("a bool, b bool", "[a, b].all(x, x)", {"a": False}, id="all-decisive"),
        pytest.param(
            "a bool, b bool", "[1].map(x, a)[0] || b", {"b": True}, id="map-short-circuit"
        ),
        pytest.param("a bool, b bool, c bool", "a ? b : c", {}, id="unknown-ternary"),
        pytest.param("a bool, b bool", "[].exists(x, a) && b", {"b": True}, id="empty"),
        pytest.param(
            "limit int, b bool",
            "([1, 2].all(x, x < limit)) || b",
            {"b": True},
            id="macro-short-circuit",
        ),
    ],
)
def test_partial_context_macros(oracle_channel, parameters, expression, provided):
    assert_partial(oracle_channel, parameters, expression, provided, pinned=False)
