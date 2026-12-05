"""CEL bindings and JSON values, compared through public permission surfaces."""

import sys
import tomllib
from pathlib import Path

import grpc
import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from packaging.requirements import Requirement

from rebac import CaveatUnsupportedError, CheckItem, ObjectRef, SchemaError, SubjectRef, backend
from rebac.schema import parse_zed, validate_schema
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
@given(attrs=MAPS, pinned=st.booleans(), as_list=st.booleans())
@example(attrs={"blocked": True}, pinned=False, as_list=False)
@example(attrs={"blocked": True}, pinned=True, as_list=True)
def test_any_parameters(oracle_channel, attrs, pinned, as_list):
    expression = "!attrs.exists(x, has(x.blocked))" if as_list else "!has(attrs.blocked)"
    assert_surfaces(
        oracle_channel,
        "attrs any",
        expression,
        {"attrs": [attrs] if as_list else attrs},
        pinned,
    )


@pytest.mark.parametrize("parameter", ["any", "map<any>", "list<any>"])
def test_dynamic_numbers_are_json_doubles(oracle_channel, parameter):
    value = [1] if parameter.startswith("list") else {"n": 1}
    expression = "type(x[0]) == double" if isinstance(value, list) else "type(x.n) == double"
    assert_surfaces(oracle_channel, f"x {parameter}", expression, {"x": value}, pinned=True)


@pytest.mark.contract("SEM.caveat-runtime-error")
@pytest.mark.parametrize("pinned", [False, True])
@pytest.mark.parametrize(
    "parameter,expression,workaround,value",
    [
        (parameter, expression, workaround, value)
        for parameter, expressions in (
            ("any", ("map", "list")),
            ("map<any>", ("map",)),
            ("list<any>", ("list",)),
        )
        for kind in expressions
        for expression, workaround, value in (
            [("attrs.n == 1", "attrs.n == 1.0", {"n": 1})]
            if kind == "map"
            else [
                ("1 in attrs", "1.0 in attrs", [1]),
                ("attrs[0] == 1", "attrs[0] == 1.0", [1]),
                ("attrs == [1, 2]", "attrs == [1.0, 2.0]", [1, 2]),
            ]
        )
    ],
)
def test_dynamic_number_comparison_divergence(
    oracle_channel, parameter, expression, workaround, value, pinned
):
    actor = subject("auth/user:1")
    context = {} if pinned else {"attrs": value}
    for body, refused in ((expression, True), (workaround, False)):
        scenario = world(
            f"""
            caveat condition(attrs {parameter}) {{ {body} }}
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
                    context=(("attrs", value),) if pinned else (),
                )
            ],
        )
        oracle = SpiceDB(oracle_channel)
        oracle.materialize(scenario)
        expected = oracle.decision(actor, "read", "spec/doc", "1", context)
        assert expected == ("HAS_PERMISSION", ())
        with materialize(scenario), library.observation_scope():
            if refused:
                with pytest.raises(CaveatUnsupportedError):
                    library.decision(actor, "read", "spec/doc", "1", context)
            else:
                assert library.decision(actor, "read", "spec/doc", "1", context) == expected


RESERVED = (
    "true false null in as break const continue else for function if import "
    "let loop package namespace return var void while"
).split()


@pytest.mark.contract("SCHEMA.cel-free-identifiers")
@pytest.mark.parametrize("name", RESERVED)
def test_reserved_parameter_names(oracle_channel, name):
    scenario = world(f'caveat condition({name} string) {{ {name} != "guest" }}')
    with pytest.raises(grpc.RpcError):
        SpiceDB(oracle_channel).materialize(scenario)
    errors = validate_schema(parse_zed(scenario.zed))
    assert any(f"parameter {name!r}" in error and "reserved" in error for error in errors)
    with pytest.raises(SchemaError, match=f"parameter '{name}'.*reserved"):
        install_schema(scenario.zed)


def test_cel_environment_preserves_recursion_limit(oracle_channel):
    original = sys.getrecursionlimit()
    requested = max(original + 100, 6000)
    try:
        sys.setrecursionlimit(requested)
        assert_surfaces(oracle_channel, "permit bool", "permit && true", {"permit": True}, False)
        assert sys.getrecursionlimit() == requested
    finally:
        sys.setrecursionlimit(original)


def test_supported_cel_version_bound():
    project = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text())
    requirements = [
        Requirement(value) for value in project["project"]["optional-dependencies"]["caveats"]
    ]
    versions = next(
        requirement.specifier for requirement in requirements if requirement.name == "cel-python"
    )
    assert "0.4.0" not in versions
    assert "0.5.0" in versions
    assert "0.6.0" not in versions


def caveat_world(parameter, expression):
    return world(
        f"""
        caveat condition({parameter}) {{ {expression} }}
        definition auth/user {{}}
        definition spec/doc {{
            relation reader: auth/user with condition
            permission read = reader
        }}
        """,
        [edge("spec/doc:1#reader@auth/user:1", caveat="condition")],
    )


def test_unrelated_caveats_do_not_consume_context(oracle_channel):
    scenario = world(
        """
        caveat flag(on bool) { on }
        caveat number(n int) { n > 0 }
        definition auth/user {}
        definition spec/group {
            relation member: auth/user
        }
        definition spec/doc {
            relation reader: auth/user with flag | auth/user with number
            relation grp: spec/group with number
            permission read = (reader + grp->member)
        }
        """,
        [
            edge("spec/doc:1#reader@auth/user:1", caveat="flag"),
            edge("spec/doc:1#reader@auth/user:2", caveat="number"),
            edge("spec/doc:1#grp@spec/group:empty", caveat="number"),
        ],
    )
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope():
        context = {"on": True, "n": "invalid"}
        assert library.decision(subject("auth/user:1"), "read", "spec/doc", "1", context) == (
            oracle.decision(subject("auth/user:1"), "read", "spec/doc", "1", context)
        )
        # Shared bulk preparation must include both actors, even when the
        # permission and request context are equal.
        context = {"on": True, "n": 1}
        answers = backend().check_bulk_permissions(
            [
                CheckItem(
                    SubjectRef.of("auth/user", actor),
                    "read",
                    ObjectRef("spec/doc", "1"),
                    context=context,
                )
                for actor in ("1", "2")
            ]
        )
        assert [answer.result.value for answer in answers] == ["HAS_PERMISSION", "HAS_PERMISSION"]


@pytest.mark.contract("SEM.caveat-runtime-error")
def test_macro_error_is_not_an_allow(oracle_channel):
    scenario = caveat_world(
        "l list<int>, n int, m int, a bool",
        "(1 in l || n % m == 0) != l.all(x, x > 0 && a)",
    )
    context = {"n": 2, "m": 0, "l": [0]}
    actor = subject("auth/user:1")
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with pytest.raises(grpc.RpcError):
        oracle.decision(actor, "read", "spec/doc", "1", context)
    with materialize(scenario), pytest.raises(CaveatUnsupportedError):
        library.decision(actor, "read", "spec/doc", "1", context)


TYPE_CASES = (
    ("bool", "x", [True, False, 0, 1, "true", [], {}]),
    ("string", 'x == "1"', ["1", "", 1, True, [], {}]),
    ("int", "x == 1", [1, 1.0, "1.0", "1e0", "+1", 1.5, "1.5", True, " 1", "0x1", [], {}]),
    ("uint", "x == x", [0, 1, "1.0", "1e0", -1, "-1", 0.5, True, [], {}]),
    ("double", "x == 1.0", [1, 1.0, "1e0", "1.0", 1.5, True, " 1", "NaN", [], {}]),
    ("bytes", 'x == b"hello"', ["aGVsbG8=", "", "aGVs\nbG8=", "hello", "aGVsbG8", 1, [1], {}]),
    (
        "timestamp",
        'x == timestamp("2020-01-01T00:00:00Z")',
        [
            "2020-01-01T00:00:00Z",
            "2020-01-01T01:00:00+01:00",
            "2020-01-01T01:00:00+00:60",
            "2020-01-01T01:00:00+00:61",
            "2020-01-01",
            "2020-01-01 00:00:00Z",
            "2020-01-01T00:00:00",
            1,
            [],
            {},
        ],
    ),
    (
        "duration",
        'x == duration("1s")',
        ["1s", "1000ms", "1h30m", "0", "1µs", "1d", "s", 1, [], {}],
    ),
    ("list<int>", "x == [1]", [[1], ["1.0"], [1.5], [True], [None], {}, "x", 1]),
    (
        "map<int>",
        'x == {"n": 1}',
        [{"n": 1}, {"n": "1e0"}, {"n": 1.5}, {"n": True}, {"n": None}, [], "x", 1],
    ),
    (
        "list<map<bool>>",
        'x == [{"n": true}]',
        [[{"n": True}], [{"n": 1}], [{"n": None}], [1], {"n": True}],
    ),
    ("map<list<string>>", 'x == {"n": ["a"]}', [{"n": ["a"]}, {"n": [1]}, {"n": "a"}, ["a"]]),
)


@pytest.mark.contract("SEM.caveat-runtime-error", "SCHEMA.cel-error-redaction")
@pytest.mark.parametrize(
    "type_name,expression,values", TYPE_CASES, ids=[case[0] for case in TYPE_CASES]
)
def test_parameter_conversion_matches_spicedb(oracle_channel, type_name, expression, values):
    scenario = caveat_world(f"x {type_name}, permit bool", f"permit || ({expression})")
    actor = subject("auth/user:1")
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    with materialize(scenario), library.observation_scope():
        for value in values:
            for permit in (False, True):
                context = {"x": value, "permit": permit}
                try:
                    expected = oracle.decision(actor, "read", "spec/doc", "1", context)
                except grpc.RpcError:
                    expected = None
                if expected is None:
                    with pytest.raises(CaveatUnsupportedError) as error:
                        library.decision(actor, "read", "spec/doc", "1", context)
                    assert error.value.__context__ is None
                    assert error.value.__cause__ is None
                    assert "redacted" in str(error.value)
                else:
                    assert library.decision(actor, "read", "spec/doc", "1", context) == expected, (
                        context
                    )


@given(value=st.integers(min_value=-1000, max_value=1000), pinned=st.booleans())
def test_nested_numeric_string_conversion(oracle_channel, value, pinned):
    assert_surfaces(
        oracle_channel,
        "x list<map<int>>",
        f"x[0].n == {value}",
        {"x": [{"n": f"{value}.0"}]},
        pinned,
    )


@pytest.mark.contract("SEM.caveat-runtime-error")
@pytest.mark.parametrize(
    "type_name,value",
    [
        ("int", "9223372036854775808"),
        ("int", "-9223372036854775809"),
        ("int", "1.000000000000000000001"),
        ("uint", "9223372036854775808"),
        ("double", "Inf"),
        ("timestamp", "2020-01-01T00:00:00.000000001Z"),
        ("timestamp", "0000-01-01T00:00:00Z"),
        ("timestamp", "2020-01-01T00:00:00+24:00"),
        ("duration", "1ns"),
    ],
)
def test_unrepresentable_conversion_is_refused(oracle_channel, type_name, value):
    scenario = caveat_world(f"x {type_name}", "x == x")
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    actor = subject("auth/user:1")
    assert oracle.decision(actor, "read", "spec/doc", "1", {"x": value}) == ("HAS_PERMISSION", ())
    with materialize(scenario), pytest.raises(CaveatUnsupportedError):
        library.decision(actor, "read", "spec/doc", "1", {"x": value})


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


@pytest.mark.contract("SEM.caveat-runtime-error")
@pytest.mark.parametrize("value", ["1e309", "1e1000000000"])
def test_double_conversion_never_overflows(oracle_channel, value):
    scenario = caveat_world("x double", "x == x")
    oracle = SpiceDB(oracle_channel)
    oracle.materialize(scenario)
    actor = subject("auth/user:1")
    assert oracle.decision(actor, "read", "spec/doc", "1", {"x": value}) == ("HAS_PERMISSION", ())
    with materialize(scenario), pytest.raises(CaveatUnsupportedError):
        library.decision(actor, "read", "spec/doc", "1", {"x": value})
