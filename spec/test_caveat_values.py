"""CEL bindings and JSON values, compared through public permission surfaces."""

import grpc
import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from rebac import CaveatUnsupportedError, SchemaError
from rebac.testing import install_schema
from spec.scenarios.library import materialize
from spec.scenarios.review import edge, subject, world
from spec.surfaces import library
from spec.surfaces.spicedb import SpiceDB
from spec.test_partial_caveat_surfaces import test_partial_context_all_surfaces as assert_surfaces

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.spicedb,
    pytest.mark.slow,
    pytest.mark.contract("SEM.caveat-partial-context", "SCHEMA.cel-activation"),
]

BUILTIN_NAMES = (
    "type",
    "string",
    "int",
    "uint",
    "bytes",
    "null_type",
    "duration",
    "timestamp",
    "list",
    "map",
    "bool",
    "double",
    "size",
    "dyn",
)


@pytest.mark.contract("SEM.caveat-builtin-names")
@given(name=st.sampled_from(BUILTIN_NAMES), pinned=st.booleans())
@example(name="type", pinned=False)
@example(name="string", pinned=True)
def test_builtin_parameter_names(oracle_channel, name, pinned):
    for provided in (
        {},
        {"permit": True},
        {name: "guest", "permit": True},
        {name: "member", "permit": True},
    ):
        assert_surfaces(
            oracle_channel,
            f"{name} string, permit bool",
            f'({name} != "guest") && permit',
            provided,
            pinned,
        )


@pytest.mark.contract("SCHEMA.cel-free-identifiers", "DIV.unbindable-parameter-name")
def test_unbindable_package_parameter_refused(oracle_channel):
    scenario = world(
        """
        caveat not_guest(google string) { google != "guest" }
        definition auth/user {}
        definition spec/doc {
            relation reader: auth/user with not_guest
            permission read = reader
        }
        """,
        [edge("spec/doc:1#reader@auth/user:1", caveat="not_guest")],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    actor = subject("auth/user:1")
    assert oracle.decision(actor, "read", "spec/doc", "1") == (
        "CONDITIONAL_PERMISSION",
        ("google",),
    )
    assert oracle.decision(actor, "read", "spec/doc", "1", {"google": "guest"}) == (
        "NO_PERMISSION",
        (),
    )
    with pytest.raises(SchemaError, match=r"parameter 'google'.*cannot be bound"):
        install_schema(scenario.zed)


MAPS = st.dictionaries(st.sampled_from(("blocked", "k")), st.booleans(), max_size=2)


@pytest.mark.contract("SEM.caveat-map-list-values")
@given(attrs=MAPS, pinned=st.booleans(), as_list=st.booleans())
@example(attrs={"blocked": True}, pinned=False, as_list=False)
@example(attrs={"blocked": True}, pinned=True, as_list=True)
def test_map_and_list_parameters(oracle_channel, attrs, pinned, as_list):
    parameters = "items list<map<any>>" if as_list else "attrs map<any>"
    expression = "!items.exists(x, has(x.blocked))" if as_list else "!has(attrs.blocked)"
    provided = {"items": [attrs]} if as_list else {"attrs": attrs}
    assert_surfaces(oracle_channel, parameters, expression, provided, pinned)


@pytest.mark.contract("SEM.caveat-map-list-values")
def test_map_presence_keeps_missing_operand(oracle_channel):
    assert_surfaces(
        oracle_channel,
        "mp map<any>, m int, n int",
        "((has(mp.k) ? m : size(mp)) > (1 / n))",
        {"mp": {"k": True}, "n": 1},
        pinned=False,
    )


@pytest.mark.contract("SEM.caveat-runtime-error")
@pytest.mark.parametrize("operator,decisive", [("||", True), ("&&", False)])
@pytest.mark.parametrize("complete", [False, True])
def test_full_and_partial_macro_short_circuit(oracle_channel, operator, decisive, complete):
    provided = {"c": decisive, "l": [1]}
    if complete:
        provided["s"] = "not-an-integer"
    assert_surfaces(
        oracle_channel,
        "c bool, l list<int>, s string",
        f"c {operator} l.map(x, int(s) > 0).exists(y, y)",
        provided,
        pinned=True,
    )


@pytest.mark.contract("SEM.caveat-runtime-error", "DIV.error-beside-unknown")
def test_known_error_beside_unknown(oracle_channel):
    scenario = world(
        """
        caveat condition(m int, n int) { (1 / n) > m }
        definition auth/user {}
        definition spec/doc {
            relation reader: auth/user with condition
            permission read = reader
        }
        """,
        [edge("spec/doc:1#reader@auth/user:1", caveat="condition")],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    actor = subject("auth/user:1")
    with pytest.raises(grpc.RpcError):
        oracle.decision(actor, "read", "spec/doc", "1", {"n": 0})
    with materialize(scenario), library.observation_scope():
        assert library.decision(actor, "read", "spec/doc", "1", {"n": 0}) == (
            "CONDITIONAL_PERMISSION",
            ("m",),
        )
        with pytest.raises(CaveatUnsupportedError):
            library.decision(actor, "read", "spec/doc", "1", {"m": 0, "n": 0})
        assert library.decision(actor, "read", "spec/doc", "1", {"m": 0, "n": 1}) == (
            oracle.decision(actor, "read", "spec/doc", "1", {"m": 0, "n": 1})
        )
