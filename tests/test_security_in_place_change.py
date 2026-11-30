"""A value changed in place is a changed field.

A field write gate (``write__<field>``) is asked for the fields a save changes,
found by comparing the instance with the values it was loaded with
(``_rebac_loaded_values``). The snapshot held the loaded objects themselves, so
a JSON object or list changed in place changed in the snapshot too: the save
reported no change, the gate was not asked, and the value was stored.
Assigning a new value was refused as intended. The snapshot now keeps a copy
of every value that can change in place.

The same comparison chooses the columns a row with redacted fields writes
back, so there an in-place change was not stored at all.
"""

from __future__ import annotations

import copy
import decimal
import json
from collections import OrderedDict

import pytest
from django.db.models import JSONField

from rebac import PermissionDenied, SubjectRef, sudo
from rebac.backends import reset_backend
from rebac.field_visibility import redacted_fields
from rebac.testing import install_schema
from tests.mechanism_policies import grant
from tests.testapp.models import MutableDoc

# A JSON column is another type on PostgreSQL (jsonb): tier 2 runs these too.
pytestmark = [pytest.mark.django_db, pytest.mark.pg_delta]

SCHEMA = """
definition auth/user {}
definition blog/mutabledoc {
    relation owner: auth/user
    relation editor: auth/user

    permission read = owner + editor
    permission write = owner + editor
    permission write__data = owner
    permission write__tags = owner
    permission read__title = owner
}
"""
OWNER = SubjectRef.of("auth/user", "owner")
EDITOR = SubjectRef.of("auth/user", "editor")
LOADED = {"k": "old", "nested": {"n": [1, 2]}}


@pytest.fixture
def doc():
    local = install_schema(SCHEMA)
    with sudo(reason="test rows"):
        row = MutableDoc.objects.create(title="t", data=copy.deepcopy(LOADED), tags=["a"])
    local.write_relationships(
        [
            grant("blog/mutabledoc", row.pk, "owner", OWNER),
            grant("blog/mutabledoc", row.pk, "editor", EDITOR),
        ]
    )
    yield row
    reset_backend()


def stored(pk: int) -> tuple[dict, list]:
    with sudo(reason="test read"):
        row = MutableDoc.objects.get(pk=pk)
    return row.data, row.tags


def in_place_key(row: MutableDoc) -> None:
    row.data["k"] = "changed in place"


def in_place_nested(row: MutableDoc) -> None:
    row.data["nested"]["n"].append(3)


def in_place_new_key(row: MutableDoc) -> None:
    row.data["added"] = True


def in_place_list(row: MutableDoc) -> None:
    row.tags.append("b")


def in_place_cleared(row: MutableDoc) -> None:
    row.data.clear()


def reassigned(row: MutableDoc) -> None:
    row.data = {"k": "reassigned"}


CHANGES = [
    in_place_key,
    in_place_nested,
    in_place_new_key,
    in_place_list,
    in_place_cleared,
    reassigned,
]


@pytest.mark.parametrize("change", CHANGES, ids=lambda change: change.__name__)
def test_a_changed_value_asks_its_field_gate(doc, change):
    row = MutableDoc.objects.with_actor(EDITOR).get(pk=doc.pk)
    change(row)
    with pytest.raises(PermissionDenied, match=r"write__(data|tags)"):
        row.save()
    assert stored(doc.pk) == (LOADED, ["a"])


@pytest.mark.parametrize("change", CHANGES, ids=lambda change: change.__name__)
def test_the_holder_of_the_field_gate_stores_the_change(doc, change):
    row = MutableDoc.objects.with_actor(OWNER).get(pk=doc.pk)
    change(row)
    row.save()
    assert stored(doc.pk) == (row.data, row.tags)
    assert stored(doc.pk) != (LOADED, ["a"])


def test_an_unchanged_value_asks_no_field_gate(doc):
    """The editor holds no field gate and changes neither field: the save is theirs."""
    row = MutableDoc.objects.with_actor(EDITOR).get(pk=doc.pk)
    assert redacted_fields(row) == frozenset()
    row.title = "retitled"
    row.save()
    with sudo(reason="test read"):
        assert MutableDoc.objects.get(pk=doc.pk).title == "retitled"


def test_a_change_undone_in_place_is_no_change(doc):
    row = MutableDoc.objects.with_actor(EDITOR).get(pk=doc.pk)
    row.data["k"] = "changed"
    row.tags.append("b")
    row.data["k"] = "old"
    row.tags.pop()
    row.save()
    assert stored(doc.pk) == (LOADED, ["a"])


def test_the_snapshot_shares_no_value_that_can_change(doc):
    row = MutableDoc.objects.with_actor(OWNER).get(pk=doc.pk)
    loaded = row._rebac_loaded_values
    assert loaded["data"] == row.data and loaded["tags"] == row.tags
    row.data["nested"]["n"].append(3)
    row.tags.append("b")
    assert loaded["data"] != row.data and loaded["tags"] != row.tags
    # A value nothing changes in place is kept as it is.
    assert loaded["title"] is row.title


def strictly_true(row: MutableDoc) -> None:
    row.data["k"] = True


def strictly_float(row: MutableDoc) -> None:
    row.data["one"] = 1.0


@pytest.mark.parametrize("change", [strictly_true, strictly_float], ids=lambda c: c.__name__)
def test_a_json_value_equal_in_python_and_different_in_the_column_is_a_change(change):
    """``True == 1`` and ``1.0 == 1`` in Python; the column stores ``true``, ``1`` and ``1.0``."""
    local = install_schema(SCHEMA)
    with sudo(reason="test rows"):
        row = MutableDoc.objects.create(title="t", data={"k": 1, "one": 1}, tags=[])
    local.write_relationships([grant("blog/mutabledoc", row.pk, "editor", EDITOR)])
    try:
        loaded = MutableDoc.objects.with_actor(EDITOR).get(pk=row.pk)
        change(loaded)
        with pytest.raises(PermissionDenied, match="write__data"):
            loaded.save()
        assert stored(row.pk) == ({"k": 1, "one": 1}, [])
    finally:
        reset_backend()


def test_a_mapping_rebuilt_in_another_order_is_no_change(doc):
    row = MutableDoc.objects.with_actor(EDITOR).get(pk=doc.pk)
    row.data = dict(reversed(list(copy.deepcopy(row.data).items())))
    assert list(row.data) != list(LOADED)
    row.title = "retitled"
    row.save()
    assert stored(doc.pk) == (LOADED, ["a"])


def test_a_row_with_a_redacted_field_stores_a_change_made_in_place(doc, settings):
    """A row with a redacted field writes back only what changed: an in-place change is one."""
    settings.REBAC_FIELD_READ_MODE = "redact"
    install_schema(SCHEMA.replace("    permission write__data = owner\n", ""))
    row = MutableDoc.objects.with_actor(EDITOR).get(pk=doc.pk)
    assert redacted_fields(row) == {"title"}
    row.data["k"] = "changed in place"
    row.save()
    data, _tags = stored(doc.pk)
    assert data["k"] == "changed in place"
    with sudo(reason="test read"):
        assert MutableDoc.objects.get(pk=doc.pk).title == "t"


class _Opaque:
    """A column value with no equality of its own: two copies of it are never equal."""

    def __init__(self, value: dict) -> None:
        self.value = value


class _Unkept(_Opaque):
    """One that can be neither pickled nor copied, and says when two are equal."""

    def __reduce_ex__(self, protocol: object) -> str:
        raise TypeError("cannot be kept")

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _Unkept) and other.value == self.value

    __hash__ = None  # type: ignore[assignment]


def _load_data_as(monkeypatch, kind: type) -> None:
    """``data`` loads as a ``kind`` and is stored from its ``value``."""
    monkeypatch.setattr(
        JSONField,
        "from_db_value",
        lambda self, value, expression, connection: (
            kind(json.loads(value)) if self.name == "data" else json.loads(value)
        ),
    )
    monkeypatch.setattr(
        JSONField,
        "get_db_prep_value",
        lambda self, value, connection, prepared=False: json.dumps(getattr(value, "value", value)),
    )


def test_a_value_that_cannot_be_kept_counts_as_changed(doc, monkeypatch):
    """With nothing to compare against, the field's gate is asked at every save."""
    _load_data_as(monkeypatch, _Unkept)
    row = MutableDoc.objects.with_actor(EDITOR).get(pk=doc.pk)
    assert row._rebac_loaded_values["data"] != row.data
    with pytest.raises(PermissionDenied, match="write__data"):
        row.save()


def test_a_value_that_cannot_be_kept_is_still_written_with_a_hidden_field(
    doc, monkeypatch, settings
):
    """A row with a hidden field writes back what changed: a value with nothing to compare
    against counts as changed there too, so an assignment to it is stored."""
    settings.REBAC_FIELD_READ_MODE = "redact"
    install_schema(SCHEMA.replace("    permission write__data = owner\n", ""))
    _load_data_as(monkeypatch, _Unkept)
    row = MutableDoc.objects.with_actor(EDITOR).get(pk=doc.pk)
    assert redacted_fields(row) == {"title"}
    row.data = _Unkept({"k": "assigned"})
    row.save()
    monkeypatch.undo()
    data, _tags = stored(doc.pk)
    assert data == {"k": "assigned"}


def test_a_value_with_no_equality_is_compared_by_identity(doc, monkeypatch):
    """A copy of such a value is never equal to it, so it is kept as it is: left alone it
    is unchanged, and the editor's save is theirs; replaced, it is a change."""
    _load_data_as(monkeypatch, _Opaque)
    row = MutableDoc.objects.with_actor(EDITOR).get(pk=doc.pk)
    assert row._rebac_loaded_values["data"] is row.data
    row.title = "retitled"
    row.save()
    row = MutableDoc.objects.with_actor(EDITOR).get(pk=doc.pk)
    row.data = _Opaque({"k": "replaced"})
    with pytest.raises(PermissionDenied, match="write__data"):
        row.save()


@pytest.mark.parametrize(
    ("loaded", "current", "same"),
    [
        ([1, 2], [1, 2], True),
        ({"a": 1, "b": [2]}, {"b": [2], "a": 1}, True),
        ([1], [True], False),
        ([1], [1.0], False),
        ({"a": (1, 2)}, {"a": [1, 2]}, False),
        ({"a": 1}, {"a": 1, "b": 2}, False),
        ({1, 2}, {2, 1}, True),
        ({"b", "a", "c"}, {"c", "a", "b"}, True),
        ({1: "a"}, {True: "a"}, False),
        ({1: "a"}, {1.0: "a"}, False),
        ({1}, {True}, False),
        (frozenset({1}), frozenset({1.0}), False),
        ([0.0], [-0.0], False),
        ([decimal.Decimal("1.0")], [decimal.Decimal("1.00")], False),
        ([decimal.Decimal("1.0")], [decimal.Decimal("1.0")], True),
        (OrderedDict(a=1, b=2), OrderedDict(b=2, a=1), False),
        (OrderedDict(a=1, b=2), OrderedDict(a=1, b=2), True),
    ],
)
def test_a_frozen_value_is_compared_strictly(loaded, current, same):
    """A value that is no JSON column's: equal pickles are the same value; otherwise the
    values are compared, a ``1`` told from a ``True`` or a ``1.0`` inside them, among a
    mapping's keys and a set's members as well."""
    from rebac.mixins import _loaded_value

    frozen = _loaded_value(loaded, json=False, encoder=None)
    assert (frozen == current) is same and (frozen != current) is not same
