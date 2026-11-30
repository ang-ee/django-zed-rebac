"""A stored policy that predates the installed code does not stop the upgrade.

The system check on relation backings (``rebac.E009``) reads the policy stored
in the database and the models of the installed code. Between an upgrade that
renames or retires a type and the ``rebac sync`` that brings the stored policy
forward, the two do not fit: the check failed, and with it every management
command that runs the checks, ``makemigrations`` and ``migrate`` among them,
which have to run before the sync can.

A relation an earlier sync wrote, which the apps no longer declare as it is
stored, is the previous release's. It is reported once, as a warning
(``rebac.W016``), and what the code declares in its place is checked instead.
Runtime evaluation is as strict as before, and a relation an administrator
wrote or edited is checked as it is.
"""

from __future__ import annotations

import io

import pytest
from django.contrib.contenttypes.models import ContentType
from django.core import checks
from django.core.management import call_command
from django.db import DatabaseError, connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from rebac import ObjectRef, SchemaError, SubjectRef, backend
from rebac.backends import reset_backend
from rebac.checks import check_field_backed_relations
from rebac.management.commands.rebac import Command
from rebac.models import PackageManagedRecord, SchemaDefinition, SchemaRelation
from rebac.schema.ast import AllowedSubject, FieldBinding, Relation

# The stored backing is a JSON column, another type on PostgreSQL: tier 2 runs these too.
pytestmark = [pytest.mark.django_db, pytest.mark.pg_delta]

READER = SubjectRef.of("auth/user", "reader")
OLD_BACKING = {"kind": "fk", "path": "previous_folder"}


@pytest.fixture
def synced():
    """The policy the installed apps declare, stored by ``rebac sync``."""
    call_command("rebac", "sync", stdout=io.StringIO())
    reset_backend()
    yield
    reset_backend()


def found() -> dict[str, list[str]]:
    by_id: dict[str, list[str]] = {}
    for issue in check_field_backed_relations():
        by_id.setdefault(issue.id, []).append(issue.msg)
    return by_id


def _stopping() -> list[checks.CheckMessage]:
    """The errors of the backing check among everything ``manage.py check`` would report."""
    return [
        issue
        for issue in checks.run_checks(tags=["rebac"])
        if issue.level >= checks.ERROR and issue.id in {"rebac.E009", "rebac.E010", "rebac.E011"}
    ]


def store(resource_type: str, name: str, *, as_synced: bool, backing=OLD_BACKING) -> None:
    """Store ``backing`` on a relation: as an earlier sync wrote it, or as an administrator did."""
    row = SchemaRelation.objects.select_related("definition").get(
        definition__resource_type=resource_type, name=name
    )
    row.backing = backing
    row.save(update_fields=["backing"])
    if as_synced:
        PackageManagedRecord.objects.filter(external_id=f"relation:{resource_type}#{name}").update(
            content_hash=Command._row_hash(row)
        )
    reset_backend()


def test_a_synced_policy_has_nothing_to_report_and_reads_no_record(synced):
    with CaptureQueriesContext(connection) as queries:
        assert found() == {}
    assert not [q["sql"] for q in queries if "rebac_packagemanagedrecord" in q["sql"]]


def test_a_relation_an_earlier_sync_wrote_is_a_warning_until_the_sync(synced):
    """The stored ``blog/post#folder`` names a field the model no longer has; the installed
    app declares the relation without it."""
    store("blog/post", "folder", as_synced=True)
    issues = found()
    assert "rebac.E009" not in issues
    [warning] = issues["rebac.W016"]
    assert "blog/post#folder" in warning and "1 relation(s)" in warning
    # No error of the check is left to stop the commands that run the checks. (The test
    # project's own models report other errors on purpose, so `check` itself is not run.)
    assert _stopping() == []
    # Evaluation is as strict as it was: the stored policy is the one in force.
    with pytest.raises(SchemaError, match=r"rebac\.E009"):
        backend().has_access(subject=READER, action="read", resource=ObjectRef("blog/post", "1"))
    # The sync brings the stored policy forward, and nothing is left to report.
    call_command("rebac", "sync", stdout=io.StringIO())
    reset_backend()
    assert found() == {}


def test_a_relation_an_administrator_edited_is_checked_as_it_is(synced):
    store("blog/post", "folder", as_synced=False)
    issues = found()
    assert "rebac.W016" not in issues
    assert any("blog/post#folder" in error for error in issues["rebac.E009"])
    assert [issue.id for issue in _stopping()] == ["rebac.E009"]


def _retired(*, managed: bool) -> None:
    """A type no installed app declares, with a relation backed by a model that is gone."""
    definition = SchemaDefinition.objects.create(resource_type="old/thing")
    row = SchemaRelation.objects.create(
        definition=definition,
        name="folder",
        allowed_subjects=[{"type": "blog/folder"}],
        backing={"kind": "fk", "path": "folder"},
    )
    if managed:
        PackageManagedRecord.objects.create(
            package="tests.testapp",
            external_id="relation:old/thing#folder",
            schema_revision=1,
            target_ct=ContentType.objects.get_for_model(SchemaRelation),
            target_pk=row.pk,
            content_hash=Command._row_hash(
                SchemaRelation.objects.select_related("definition").get(pk=row.pk)
            ),
            last_synced_at=timezone.now(),
        )
    reset_backend()


def test_a_type_the_code_retired_is_a_warning(synced):
    _retired(managed=True)
    issues = found()
    assert "rebac.E009" not in issues
    [warning] = issues["rebac.W016"]
    assert "old/thing#folder" in warning


def test_a_relation_no_sync_wrote_is_checked_as_it_is(synced):
    _retired(managed=False)
    issues = found()
    assert "rebac.W016" not in issues
    assert any("old/thing#folder" in error for error in issues["rebac.E009"])


def test_what_the_code_declares_in_its_place_is_checked(synced, monkeypatch):
    """The relation the apps declare now does not resolve either: that is an error of the
    installed code, and no sync cures it."""
    store("blog/post", "folder", as_synced=True)
    declared = Relation(
        "folder", (AllowedSubject("blog/folder"),), backing=FieldBinding("renamed_folder")
    )
    monkeypatch.setattr(
        "rebac.checks.declared_relations", lambda: {("blog/post", "folder"): declared}
    )
    issues = found()
    [error] = issues["rebac.E009"]
    assert "blog/post#folder" in error and "renamed_folder" in error
    assert "previous_folder" not in error
    assert "blog/post#folder" in issues["rebac.W016"][0]


def test_a_source_that_cannot_be_read_defers_nothing(synced, monkeypatch):
    store("blog/post", "folder", as_synced=True)
    monkeypatch.setattr("rebac.checks.declared_relations", lambda: None)
    issues = found()
    assert "rebac.W016" not in issues
    assert any("previous_folder" in error for error in issues["rebac.E009"])


def test_a_subject_relation_the_stored_policy_does_not_hold_yet_is_a_warning(synced, monkeypatch):
    """A model names its subject relation (``Meta.rebac_subject_relation``). The app declares
    it and the stored policy does not hold it yet: the sync adds it."""
    SchemaRelation.objects.filter(
        definition__resource_type="blog/subjectcontainer", name="member"
    ).delete()
    reset_backend()
    issues = found()
    assert "rebac.E011" not in issues
    assert "blog/subjectcontainer#member" in issues["rebac.W016"][0]
    # Declared by no app, it is the model that is wrong.
    monkeypatch.setattr("rebac.checks.declared_relations", lambda: {})
    issues = found()
    assert "rebac.W016" not in issues
    assert any("blog/subjectcontainer" in error for error in issues["rebac.E011"])


def test_a_relation_stored_as_the_code_declares_it_is_checked_as_it_is(synced, monkeypatch):
    """Stored and declared agree, and the backing does not fit the models: the code is
    wrong, the stored policy is not behind it."""
    store("blog/post", "folder", as_synced=True)
    stored = next(
        relation
        for relation in backend().schema().get_definition("blog/post").relations
        if relation.name == "folder"
    )
    monkeypatch.setattr(
        "rebac.checks.declared_relations", lambda: {("blog/post", "folder"): stored}
    )
    issues = found()
    assert "rebac.W016" not in issues
    assert any("previous_folder" in error for error in issues["rebac.E009"])


def test_a_row_written_again_by_hand_is_an_administrators(synced):
    """Deleted and created again with what a sync had written: the record left behind names
    the row that is gone, not this one."""
    store("blog/post", "folder", as_synced=True)
    row = SchemaRelation.objects.get(definition__resource_type="blog/post", name="folder")
    again = {
        field.name: getattr(row, field.name)
        for field in row._meta.concrete_fields
        if not field.primary_key
    }
    row.delete()
    assert SchemaRelation.objects.create(**again).pk != row.pk
    reset_backend()
    issues = found()
    assert "rebac.W016" not in issues
    assert any("blog/post#folder" in error for error in issues["rebac.E009"])


def test_a_row_two_packages_have_written_differently_is_checked_as_it_is(synced):
    """A relation that moved between packages keeps the first one's record until it is
    pruned. A row that holds what the other record says is no proof of what the last sync
    wrote."""
    row = SchemaRelation.objects.select_related("definition").get(
        definition__resource_type="blog/post", name="folder"
    )
    ours = PackageManagedRecord.objects.get(external_id="relation:blog/post#folder")
    row.backing = OLD_BACKING
    row.save(update_fields=["backing"])
    PackageManagedRecord.objects.create(
        package="a.package.that.owned.it",
        external_id=ours.external_id,
        schema_revision=1,
        target_ct=ours.target_ct,
        target_pk=row.pk,
        content_hash=Command._row_hash(row),
        last_synced_at=timezone.now(),
    )
    reset_backend()
    issues = found()
    assert "rebac.W016" not in issues
    assert any("previous_folder" in error for error in issues["rebac.E009"])


def test_a_subject_relation_the_code_declares_is_checked_as_declared(synced, monkeypatch):
    """The sync will write the relation the apps declare: a backing of it that fits no model
    is reported now, not after the sync has stored it."""
    SchemaRelation.objects.filter(
        definition__resource_type="blog/subjectcontainer", name="member"
    ).delete()
    reset_backend()
    declared = Relation(
        "member", (AllowedSubject("auth/user"),), backing=FieldBinding("no_such_column")
    )
    monkeypatch.setattr(
        "rebac.checks.declared_relations",
        lambda: {("blog/subjectcontainer", "member"): declared},
    )
    issues = found()
    assert "rebac.E011" not in issues
    assert any(
        "blog/subjectcontainer#member" in error and "no_such_column" in error
        for error in issues["rebac.E009"]
    )
    assert "blog/subjectcontainer#member" in issues["rebac.W016"][0]


@pytest.mark.parametrize("failure", [DatabaseError, RuntimeError])
def test_records_that_cannot_be_read_defer_nothing(synced, monkeypatch, failure):
    store("blog/post", "folder", as_synced=True)

    def refused(*args, **kwargs):
        raise failure("no such table: rebac_packagemanagedrecord")

    monkeypatch.setattr(PackageManagedRecord.objects, "filter", refused)
    issues = found()
    assert "rebac.W016" not in issues
    assert any("previous_folder" in error for error in issues["rebac.E009"])
