"""``rebac check`` refuses the sources ``rebac sync`` refuses before it writes.

``check`` parsed and validated each installed app's source alone. ``sync`` does more
before it writes a row: it refuses a definition or a caveat declared twice, by two apps or
twice in one source, and a subject relation that names a permission, or no relation, of a
type another app declares. ``check`` passed each of those, and ``sync --check`` on the same
sources refused them. Both read the sources through one pass now
(``rebac.schema.sources.InstalledSources``): ``check`` refuses what ``sync`` refuses there,
in the same words, and reports every refusal where ``sync`` stops at the first.
"""

from __future__ import annotations

import io

import pytest
from django.core.management import call_command

from rebac.models import SchemaCaveat, SchemaDefinition
from rebac.schema import ParseError
from tests.test_installed_sources import (
    EXPECTED_COLON,
    GROUPS,
    INVALID,
    NAMES_A_PERMISSION,
    PERMISSION_SUBJECT,
    UNDEFINED,
    UNPARSABLE,
    install_sources,
    refused,
)

pytestmark = pytest.mark.django_db

EFFECTIVE = "Effective schema validation failed"

# What 0.39.0's ``check`` passed and its ``sync --check`` refused, one set of sources for
# each kind: the sources by app, what ``sync`` raises, and the line both commands write
# (for a duplicate, the line ``check`` writes is what ``sync`` raises).
PASSED_BY_CHECK = {
    "a definition two apps declare": (
        {
            "app.one": "definition auth/user {}\ndefinition shared/type {}\n",
            "app.two": "definition shared/type {}\n",
        },
        "Duplicate definition 'shared/type' found in app.one and app.two",
        "Duplicate definition 'shared/type' found in app.one and app.two",
    ),
    "a definition one source declares twice": (
        {"app.one": "definition shared/type {}\ndefinition shared/type {}\n"},
        "Duplicate definition 'shared/type' found in app.one and app.one",
        "Duplicate definition 'shared/type' found in app.one and app.one",
    ),
    "a caveat two apps declare": (
        {"app.one": "caveat recent() { true }\n", "app.two": "caveat recent() { true }\n"},
        "Duplicate caveat 'recent' found in app.one and app.two",
        "Duplicate caveat 'recent' found in app.one and app.two",
    ),
    "a caveat one source declares twice": (
        {"app.one": "caveat recent() { true }\ncaveat recent() { true }\n"},
        "Duplicate caveat 'recent' found in app.one and app.one",
        "Duplicate caveat 'recent' found in app.one and app.one",
    ),
    "a subject relation that names another app's permission": (
        {"app.groups": GROUPS, "app.docs": PERMISSION_SUBJECT},
        EFFECTIVE,
        f"  effective schema: {NAMES_A_PERMISSION}; relationship subjects may reference",
    ),
    "a subject relation another app's type does not declare": (
        {
            "app.groups": GROUPS,
            "app.docs": "definition docs/document {\n relation viewer: auth/group#nobody\n}\n",
        },
        EFFECTIVE,
        "  effective schema: docs/document#viewer: subject relation auth/group#nobody "
        "does not name a declared relation; relationship subjects may reference",
    ),
    "a recursion the compiler refuses (rebac.E016)": (
        {
            "app.docs": "definition auth/user {}\ndefinition docs/folder {\n relation parent: docs/folder\n"
            " relation viewer: auth/user\n permission read = viewer - parent->read\n}\n"
        },
        EFFECTIVE,
        "  effective schema: Recursive permission component",
    ),
}


@pytest.mark.parametrize("case", sorted(PASSED_BY_CHECK))
def test_check_refuses_what_sync_refuses_before_it_writes(case, monkeypatch, tmp_path):
    sources, raised, written = PASSED_BY_CHECK[case]
    install_sources(monkeypatch, tmp_path, sources)

    for flags in (["--check"], []):
        message, stderr = refused("sync", *flags)
        assert message == raised
        if raised == EFFECTIVE:
            [line] = stderr.splitlines()
            assert line.startswith(written)
    assert not SchemaDefinition.objects.exists()
    assert not SchemaCaveat.objects.exists()

    message, stderr = refused("check")
    assert message == "Schema check failed."
    [line] = stderr.splitlines()
    assert line.startswith(written)


def test_check_and_sync_refuse_a_source_that_is_not_valid_in_the_same_words(monkeypatch, tmp_path):
    """Both refused it already: the errors they write are the same lines."""
    install_sources(monkeypatch, tmp_path, {"app.one": INVALID})
    message, written_by_sync = refused("sync", "--check")
    assert message == "Schema validation failed for app.one"
    message, written_by_check = refused("check")
    assert message == "Schema check failed."
    assert written_by_check == written_by_sync == f"  app.one: {UNDEFINED}\n"


def test_check_reports_a_source_that_does_not_parse_and_sync_raises_it(monkeypatch, tmp_path):
    install_sources(monkeypatch, tmp_path, {"app.one": UNPARSABLE})
    message, stderr = refused("sync", "--check", by=ParseError)
    assert (message, stderr) == (EXPECTED_COLON, "")
    message, stderr = refused("check")
    assert message == "Schema check failed."
    assert stderr == f"app.one: {EXPECTED_COLON}\n"


def test_check_reports_every_refusal_where_sync_stops_at_the_first(monkeypatch, tmp_path):
    install_sources(
        monkeypatch,
        tmp_path,
        {
            "app.one": INVALID,
            "app.two": UNPARSABLE,
            "app.three": "definition one/item {}\n" + GROUPS,
            "app.four": PERMISSION_SUBJECT,
        },
    )
    message, stderr = refused("check")
    assert message == "Schema check failed."
    invalid, unparsable, duplicate, effective = stderr.splitlines()
    assert invalid == f"  app.one: {UNDEFINED}"
    assert unparsable == f"app.two: {EXPECTED_COLON}"
    assert duplicate == "Duplicate definition 'one/item' found in app.one and app.three"
    assert effective.startswith(f"  effective schema: {NAMES_A_PERMISSION}")

    message, stderr = refused("sync", "--check")
    assert message == "Schema validation failed for app.one"
    assert stderr.splitlines() == [invalid]


def test_an_error_of_one_source_is_not_reported_again_for_the_sources_together(
    monkeypatch, tmp_path
):
    """A source that holds both ends of the subject relation is refused for it once."""
    install_sources(monkeypatch, tmp_path, {"app.one": GROUPS + PERMISSION_SUBJECT})
    message, stderr = refused("check")
    assert message == "Schema check failed."
    [line] = stderr.splitlines()
    assert line.startswith(f"  app.one: {NAMES_A_PERMISSION}")


# What both commands accept: the sources by app.
ACCEPTED = {
    "a subject relation another app declares": {
        "app.groups": GROUPS,
        "app.docs": "definition docs/document {\n"
        " relation viewer: auth/group#member\n"
        " permission read = viewer\n"
        "}\n",
    },
    # No source declares the type: nothing says the name is not a relation of it.
    "a subject relation of a type no app declares": {
        "app.docs": "definition docs/document {\n relation viewer: absent/type#member\n}\n",
    },
    "a caveat and a definition of one name": {
        "app.one": "caveat recent() { true }\ndefinition recent {}\n",
    },
    "one relation name in two definitions": {
        "app.one": "definition auth/user {}\ndefinition one/item {\n relation owner: auth/user\n}\n",
        "app.two": "definition two/item {\n relation owner: auth/user\n}\n",
    },
}


@pytest.mark.parametrize("case", sorted(ACCEPTED))
def test_check_accepts_what_sync_accepts(case, monkeypatch, tmp_path):
    install_sources(monkeypatch, tmp_path, ACCEPTED[case])
    stdout, stderr = io.StringIO(), io.StringIO()
    call_command("rebac", "check", stdout=stdout, stderr=stderr)
    assert (stdout.getvalue().strip(), stderr.getvalue()) == ("OK", "")
    stdout = io.StringIO()
    call_command("rebac", "sync", stdout=stdout, stderr=stderr)
    assert stdout.getvalue().splitlines()[-1] == "Sync complete."
    assert stderr.getvalue() == ""


def test_check_reads_no_table_and_writes_none(monkeypatch, tmp_path, django_assert_num_queries):
    install_sources(monkeypatch, tmp_path, {"app.groups": GROUPS, "app.docs": PERMISSION_SUBJECT})
    with django_assert_num_queries(0):
        refused("check")
