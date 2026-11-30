"""One pass reads, parses and validates the installed apps' schema sources for every reader.

``rebac sync``, ``rebac check``, ``rebac build-zed`` and the system check that asks what
the apps declare (``declared_relations``) each walked the installed apps and parsed their
sources in a loop of their own, and each validated something else. They read them through
``rebac.schema.sources.InstalledSources`` now. The tests here hold what each reader took
from its own loop: ``sync`` and ``build-zed`` accept and refuse what they did, in the
words they used, and ``declared_relations`` returns what it returned. What changed for
``check`` is in ``tests/test_check_refuses_what_sync_refuses.py``.
"""

from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.core.management import call_command, get_commands
from django.core.management.base import CommandError

from rebac.models import SchemaDefinition
from rebac.schema import ParseError
from rebac.schema.sources import InstalledSources, declared_relations

GROUPS = (
    "definition auth/user {}\n"
    "definition auth/group {\n"
    " relation member: auth/user\n"
    " permission effective_member = member\n"
    "}\n"
)
# Parses, and ``validate_schema`` refuses it.
INVALID = "definition one/item {\n permission read = nobody\n}\n"
UNDEFINED = "one/item: undefined reference 'nobody' in expression"
# Does not parse.
UNPARSABLE = "definition two/item {\n relation owner auth/user\n}\n"
EXPECTED_COLON = "Expected punct=':' at line 2, col 17; got type='auth/user'"
# Valid alone, and refused beside ``GROUPS``: the subject relation names a permission.
PERMISSION_SUBJECT = (
    "definition docs/document {\n relation viewer: auth/group#effective_member\n}\n"
)
NAMES_A_PERMISSION = (
    "docs/document#viewer: subject relation auth/group#effective_member names a permission"
)


def install_sources(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sources: dict[str, str | None]
) -> None:
    """Install ``sources`` as the schema sources of the installed apps, by app name, in order.

    ``None`` gives the app a directory where its source should be: no reader can read it.
    """
    get_commands()  # The command is found among the real apps, before they are replaced.
    configs = []
    for name, text in sources.items():
        root = tmp_path / name
        root.mkdir()
        if text is None:
            (root / "permissions.zed").mkdir()
        else:
            (root / "permissions.zed").write_text(text, encoding="utf-8")
        configs.append(SimpleNamespace(name=name, path=str(root)))
    monkeypatch.setattr(apps, "get_app_configs", lambda: configs)


def refused(*args: str, by: type[Exception] = CommandError) -> tuple[str, str]:
    """Run ``rebac`` with ``args``, which ``by`` refuses: its message and what stderr got."""
    stderr = io.StringIO()
    with pytest.raises(by) as raised:
        call_command("rebac", *args, stdout=io.StringIO(), stderr=stderr, no_color=True)
    return str(raised.value), stderr.getvalue()


def built(tmp_path: Path) -> str:
    out = tmp_path / "effective.zed"
    call_command("rebac", "build-zed", "--out", str(out), stdout=io.StringIO())
    return out.read_text(encoding="utf-8")


# ---------- The pass ----------


def test_each_refusal_says_what_it_is_and_whose(monkeypatch, tmp_path):
    install_sources(
        monkeypatch,
        tmp_path,
        {
            "app.one": INVALID,
            "app.two": UNPARSABLE,
            "app.three": "caveat recent() { true }\ndefinition one/item {}\n" + GROUPS,
            "app.four": "caveat recent() { true }\n" + PERMISSION_SUBJECT,
        },
    )
    installed = InstalledSources()
    found = list(installed.refusals())

    assert [(refusal.kind, refusal.package) for refusal in found] == [
        ("invalid", "app.one"),
        ("unparsable", "app.two"),
        ("duplicate", "app.three"),
        ("duplicate", "app.four"),
        ("effective", ""),
    ]
    invalid, unparsable, definition, caveat, effective = found
    assert invalid.errors == (UNDEFINED,)
    assert isinstance(unparsable.cause, ParseError) and str(unparsable.cause) == EXPECTED_COLON
    assert (definition.name, definition.previous) == ("definition 'one/item'", "app.one")
    assert (caveat.name, caveat.previous) == ("caveat 'recent'", "app.three")
    [error] = effective.errors
    assert error.startswith(NAMES_A_PERMISSION)
    # Every source that parsed, refused or not, in the order of the apps.
    assert [source.app_config.name for source in installed.sources] == [
        "app.one",
        "app.three",
        "app.four",
    ]
    assert [source.path.parent.name for source in installed.sources] == [
        "app.one",
        "app.three",
        "app.four",
    ]
    assert installed.sources[0].schema.get_definition("one/item") is not None


def test_a_caveat_and_a_definition_of_one_name_are_not_duplicates(monkeypatch, tmp_path):
    install_sources(
        monkeypatch, tmp_path, {"app.one": "caveat recent() { true }\ndefinition recent {}\n"}
    )
    assert list(InstalledSources().refusals()) == []


def test_without_validation_only_parse_errors_and_duplicates_are_refused(monkeypatch, tmp_path):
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
    found = InstalledSources(validate=False).refusals()
    assert [(refusal.kind, refusal.package) for refusal in found] == [
        ("unparsable", "app.two"),
        ("duplicate", "app.three"),
    ]


def test_the_pass_reads_no_source_after_the_refusal_its_caller_stops_at(monkeypatch, tmp_path):
    install_sources(monkeypatch, tmp_path, {"app.one": INVALID, "app.two": None})
    installed = InstalledSources()
    refusals = installed.refusals()
    assert next(refusals).kind == "invalid"
    # The source that cannot be read raises where it is reached, as in each reader's own loop.
    with pytest.raises(IsADirectoryError, match="REBAC schema source is not a file"):
        next(refusals)


# ---------- sync ----------


@pytest.mark.django_db
def test_sync_stops_at_its_first_refusal(monkeypatch, tmp_path):
    """The source after it is never read: here it could not be."""
    install_sources(
        monkeypatch,
        tmp_path,
        {"app.one": INVALID, "app.two": "definition one/item {}\n", "app.three": None},
    )
    message, stderr = refused("sync")
    assert message == "Schema validation failed for app.one"
    assert stderr.splitlines() == [f"  app.one: {UNDEFINED}"]
    assert not SchemaDefinition.objects.exists()


@pytest.mark.django_db
def test_sync_raises_what_the_parser_raised(monkeypatch, tmp_path):
    install_sources(monkeypatch, tmp_path, {"app.one": GROUPS, "app.two": UNPARSABLE})
    message, stderr = refused("sync", by=ParseError)
    assert message == EXPECTED_COLON
    assert stderr == ""
    assert not SchemaDefinition.objects.exists()


@pytest.mark.django_db
def test_sync_of_one_package_validates_every_source(monkeypatch, tmp_path):
    install_sources(monkeypatch, tmp_path, {"app.one": GROUPS, "app.two": PERMISSION_SUBJECT})
    message, stderr = refused("sync", "--package", "app.one")
    assert message == "Effective schema validation failed"
    [line] = stderr.splitlines()
    assert line.startswith(f"  effective schema: {NAMES_A_PERMISSION}")
    assert not SchemaDefinition.objects.exists()


@pytest.mark.django_db
def test_sync_of_one_package_writes_that_package_alone(monkeypatch, tmp_path):
    install_sources(
        monkeypatch,
        tmp_path,
        {
            "app.one": GROUPS,
            "app.two": "definition docs/document {\n relation owner: auth/user\n}\n",
        },
    )
    out = io.StringIO()
    call_command("rebac", "sync", "--package", "app.two", stdout=out)
    assert set(SchemaDefinition.objects.values_list("resource_type", flat=True)) == {
        "docs/document"
    }
    assert [line for line in out.getvalue().splitlines() if line.startswith("->")] == [
        f"-> app.two ({tmp_path / 'app.two' / 'permissions.zed'})"
    ]


# ---------- build-zed ----------


def test_build_zed_does_not_validate_its_sources(monkeypatch, tmp_path):
    """It writes sources ``sync`` refuses: an undefined reference, a permission as a subject."""
    install_sources(
        monkeypatch,
        tmp_path,
        {"app.one": INVALID, "app.two": GROUPS, "app.three": PERMISSION_SUBJECT},
    )
    text = built(tmp_path)
    assert "permission read = nobody" in text
    assert "relation viewer: auth/group#effective_member" in text


@pytest.mark.parametrize(
    ("declaration", "name"),
    [
        ("definition shared/type {}\n", "definition 'shared/type'"),
        ("caveat recent() { true }\n", "caveat 'recent'"),
    ],
    ids=["definition", "caveat"],
)
def test_build_zed_refuses_a_duplicate_and_names_the_later_app_by_name(
    declaration, name, monkeypatch, tmp_path
):
    """It takes the apps by name, whatever their order, and names the one it was reading."""
    install_sources(monkeypatch, tmp_path, {"app.two": declaration, "app.one": declaration})
    message, stderr = refused("build-zed", "--out", str(tmp_path / "effective.zed"))
    assert message == f"Duplicate {name} found in app.two"
    assert stderr == ""
    assert not (tmp_path / "effective.zed").exists()


def test_build_zed_refuses_a_declaration_one_source_makes_twice(monkeypatch, tmp_path):
    install_sources(
        monkeypatch, tmp_path, {"app.one": "definition shared/type {}\ndefinition shared/type {}\n"}
    )
    message, _stderr = refused("build-zed", "--out", str(tmp_path / "effective.zed"))
    assert message == "Duplicate definition 'shared/type' found in app.one"


def test_build_zed_raises_what_the_parser_raised(monkeypatch, tmp_path):
    install_sources(monkeypatch, tmp_path, {"app.one": UNPARSABLE})
    message, _stderr = refused("build-zed", "--out", str(tmp_path / "effective.zed"), by=ParseError)
    assert message == EXPECTED_COLON


# ---------- declared_relations ----------


def test_declared_relations_are_those_of_every_source_by_type_and_name(monkeypatch, tmp_path):
    install_sources(
        monkeypatch,
        tmp_path,
        {
            "app.one": GROUPS,
            # Not valid, and declared all the same: the sync reports why, not this reader.
            "app.two": "definition docs/document {\n"
            " relation folder: docs/folder // rebac:field=folder\n"
            " permission read = nobody\n"
            "}\n",
        },
    )
    declared = declared_relations()
    assert declared is not None
    assert sorted(declared) == [("auth/group", "member"), ("docs/document", "folder")]
    folder = declared["docs/document", "folder"]
    assert folder.name == "folder" and folder.backing is not None
    assert [subject.type for subject in folder.allowed_subjects] == ["docs/folder"]


def test_declared_relations_take_the_later_source_of_a_relation_declared_twice(
    monkeypatch, tmp_path
):
    install_sources(
        monkeypatch,
        tmp_path,
        {
            "app.one": "definition docs/document {\n relation owner: auth/user\n}\n",
            "app.two": "definition docs/document {\n relation owner: auth/group\n}\n",
        },
    )
    declared = declared_relations()
    assert declared is not None
    [subject] = declared["docs/document", "owner"].allowed_subjects
    assert subject.type == "auth/group"


@pytest.mark.parametrize("broken", [UNPARSABLE, None], ids=["unparsable", "unreadable"])
def test_declared_relations_are_unknown_when_a_source_cannot_be_read_or_parsed(
    broken, monkeypatch, tmp_path
):
    install_sources(monkeypatch, tmp_path, {"app.one": GROUPS, "app.two": broken})
    assert declared_relations() is None
