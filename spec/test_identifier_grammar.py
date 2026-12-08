"""Legacy names warn where the pinned external WriteSchema refuses them."""

import string
from io import StringIO

import grpc
import pytest
from authzed.api import v1
from django.apps import apps
from django.core import checks
from django.core.management import call_command
from hypothesis import given
from hypothesis import strategies as st

from rebac import ObjectRef, RelationshipTuple, SubjectRef, backend, write_relationships
from rebac.backends import reset_backend
from rebac.schema import ParseError, parse_zed
from spec.surfaces.spicedb import SpiceDB

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.spicedb,
    pytest.mark.contract("SCHEMA.identifier-grammar", "SCHEMA.spicedb-accepts-same"),
    pytest.mark.usefixtures("supported_startup_models"),
]
KINDS = ("definition", "relation", "permission", "caveat")
KEYWORDS = ("definition", "relation", "permission", "caveat", "nil", "with")


def declaration(kind, name):
    if kind == "definition":
        return f"definition {name} {{}}"
    if kind == "caveat":
        return f"caveat {name}(value int) {{ value > 0 }}"
    member = (
        f"relation {name}: user"
        if kind == "relation"
        else f"relation viewer: user\npermission {name} = viewer"
    )
    return f"definition user {{}}\ndefinition document {{\n{member}\n}}"


@pytest.fixture
def agreement(oracle_channel, tmp_path, monkeypatch):
    source = tmp_path / "permissions.zed"
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)

    def observe(text, accepted, *, parseable=True, name=None):
        reset_backend()
        source.write_text(text)
        if parseable:
            parse_zed(text)
        else:
            with pytest.raises(ParseError):
                parse_zed(text)
        warnings = [
            issue
            for issue in checks.run_checks(tags=["rebac"], databases=["default"])
            if issue.id == "rebac.W023"
        ]
        assert bool(warnings) == (parseable and not accepted), warnings
        for warning in warnings:
            assert warning.level == checks.WARNING
            assert "SpiceDB export will refuse" in warning.msg
            assert "must" in warning.msg or "reserved SpiceDB keyword" in warning.msg
        if warnings and name is not None:
            assert any(repr(name) in warning.msg for warning in warnings), warnings
        oracle = SpiceDB(oracle_channel)
        if accepted:
            oracle.schema.WriteSchema(v1.WriteSchemaRequest(schema=text), **oracle.rpc)
        else:
            with pytest.raises(grpc.RpcError) as refused:
                oracle.schema.WriteSchema(v1.WriteSchemaRequest(schema=text), **oracle.rpc)
            assert refused.value.code() == grpc.StatusCode.INVALID_ARGUMENT

    yield observe
    reset_backend()


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("name", ("Abc", "aBc", "_abc", "abc_", "a", "ab", "a" * 65))
def test_case_length_and_endpoints(agreement, kind, name):
    # Caveat names accepted by WriteSchema must not get namespace warnings.
    agreement(declaration(kind, name), kind == "caveat", name=name)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("name", KEYWORDS)
def test_reserved_words_keep_legacy_parser_behavior(agreement, kind, name):
    # 0.42.3 accepted keywords as members, but not as bare types or caveats.
    agreement(
        declaration(kind, name), False, parseable=kind in {"relation", "permission"}, name=name
    )


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("name", ("abc-def", "abc.def", "abc|def", "abc😀", "éclair", "12abc"))
def test_unparsable_identifiers_stay_refused(agreement, kind, name):
    agreement(
        declaration(kind, name), kind == "caveat" and name in {"éclair", "12abc"}, parseable=False
    )


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(
    "name", ("abc", "a0z", "a_b", "read__title", "a" * 64, "self", "expiration")
)
def test_accepted_identifiers(agreement, kind, name):
    agreement(declaration(kind, name), True)


@pytest.mark.parametrize("kind", KINDS)
def test_use_keeps_legacy_parser_subset(agreement, kind):
    agreement(declaration(kind, "use"), True, parseable=kind in {"relation", "permission"})


@pytest.mark.parametrize(
    "name, accepted",
    (
        ("abc/def", True),
        ("abc/def/ghi", True),
        ("abc/use", True),
        ("a" * 64 + "/" + "b" * 63, True),
        ("a" * 64 + "/" + "b" * 64, False),
        ("a" * 65 + "/bbb", False),
        ("hr/employee", False),
        ("abc/de", False),
        ("abc/Def", False),
        ("abc/def_", False),
        ("abc/with", False),
        ("with/abc", False),
    ),
)
def test_definition_paths(agreement, name, accepted):
    agreement(declaration("definition", name), accepted, name=name)


@pytest.mark.parametrize("name", ("Upper/Short", "a/b", "_abc/x_", "abc/use"))
def test_caveat_paths_remain_outside_local_subset(agreement, name):
    agreement(declaration("caveat", name), True, parseable=False)


def test_long_caveat_keeps_its_own_grammar(agreement):
    agreement(declaration("caveat", "a" * 129), True)


@pytest.mark.parametrize("kind", ("definition", "caveat"))
@pytest.mark.parametrize("name", ("abc//def", "abc/", "/abc"))
def test_unparsable_path_segments(agreement, kind, name):
    agreement(declaration(kind, name), False, parseable=False)


@pytest.mark.parametrize(
    "member, parseable, name",
    (
        ("relation viewer: Upper", True, "Upper"),
        ("relation viewer: user#Upper", True, "Upper"),
        ("relation viewer: user with with", False, "with"),
        ("relation viewer: user\npermission read = Upper", True, "Upper"),
        ("relation parent: document\npermission read = parent->Upper", True, "Upper"),
        ("relation viewer: user\npermission read = with", True, "with"),
    ),
)
def test_identifier_references_warn(agreement, member, parseable, name):
    text = f"definition user {{}}\ndefinition document {{\n{member}\n}}"
    agreement(text, False, parseable=parseable, name=name)


# This generator emits literal Zed independently of the library parser.
NAME = st.builds(
    lambda first, middle, last: first + middle + last,
    st.sampled_from(string.ascii_lowercase),
    st.text(string.ascii_lowercase + string.digits + "_", min_size=1, max_size=62),
    st.sampled_from(string.ascii_lowercase + string.digits),
)


@pytest.mark.parametrize("kind", KINDS)
@given(name=NAME)
def test_generated_names_write_schema(agreement, kind, name):
    if name in (*KEYWORDS, "use"):
        name = "x" + name
    agreement(declaration(kind, name), True)


@pytest.mark.parametrize("prefix_length", (63, 64))
def test_subject_type_prefix_boundary(agreement, prefix_length):
    name = "a" * prefix_length + "/bbb"
    text = f"definition {name} {{}}\ndefinition document {{\nrelation reader: {name}\n}}"
    agreement(text, prefix_length == 63, name=name)


@pytest.mark.parametrize("skip_checks", (True, False))
def test_legacy_type_keeps_stored_grants_and_commands_warn(tmp_path, monkeypatch, skip_checks):
    text = """// @rebac_package: spec.app
// @rebac_package_version: 1.0.0
// @rebac_schema_revision: 1
definition person {}
definition hr/employee {
    relation viewer: person
    permission read = viewer
}
"""
    source = tmp_path / "permissions.zed"
    source.write_text(text)
    monkeypatch.setattr(apps.get_app_config("spec_app"), "rebac_schema", str(source), raising=False)
    try:
        call_command("rebac", "sync", stdout=StringIO(), stderr=StringIO())
        resource = ObjectRef("hr/employee", "employee-1")
        actor = SubjectRef.of("person", "reader")
        write_relationships([RelationshipTuple(resource, "viewer", actor)])
        for command in ("check", "sync", "build-zed"):
            output = StringIO()
            options = (
                {"check": True}
                if command == "sync"
                else {"out": str(tmp_path / "effective.zed")}
                if command == "build-zed"
                else {}
            )
            call_command(
                "rebac", command, skip_checks=skip_checks, stdout=output, stderr=output, **options
            )
            assert output.getvalue().count("rebac.W023") == 1, output.getvalue()
            assert "'hr/employee'" in output.getvalue()
            assert "3-64" in output.getvalue()
            reset_backend()
            assert backend().check_access(subject=actor, action="read", resource=resource).allowed
        # A deployment can use only stored policy: it must still get the warning.
        monkeypatch.delattr(apps.get_app_config("spec_app"), "rebac_schema")
        warnings = [
            issue
            for issue in checks.run_checks(tags=["rebac"], databases=["default"])
            if issue.id == "rebac.W023"
        ]
        assert len(warnings) == 1
        assert "'hr/employee'" in warnings[0].msg
        for command in ("check", "sync", "build-zed"):
            output = StringIO()
            options = (
                {"check": True}
                if command == "sync"
                else {"out": str(tmp_path / "effective.zed")}
                if command == "build-zed"
                else {}
            )
            call_command(
                "rebac", command, skip_checks=skip_checks, stdout=output, stderr=output, **options
            )
            assert output.getvalue().count("rebac.W023") == 1, output.getvalue()
    finally:
        reset_backend()
