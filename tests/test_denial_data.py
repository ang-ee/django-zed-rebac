"""A refusal says what it refused as data, not only in its message.

``PermissionDenied`` carried a message and nothing else. The denial audit took
the refused action back out of that message, split on the word " cannot ", and
the row from the instance being saved: a gate that worded its refusal otherwise
named nothing, and a caller that wanted to know what was refused had the same
text to parse.

Here every write gate's refusal carries ``actor``, ``action`` and ``resource``,
its message is the one 0.39.0 raised, and the exception is constructed, caught,
copied and pickled as before.
"""

from __future__ import annotations

import copy
import pickle

import pytest
from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from django.db.models import Value

from rebac import ObjectRef, PermissionDenied, RelationshipTuple, SubjectRef, sudo, to_object_ref
from rebac.errors import RebacError
from tests.denied_writes import ALICE, REFUSED, build_world
from tests.testapp.models import Post

pytestmark = pytest.mark.django_db

POST = ObjectRef("blog/post", "7")


@pytest.fixture
def world(settings):
    settings.REBAC_FIELD_READ_MODE = "redact"
    return build_world()


@pytest.mark.parametrize("refused", REFUSED, ids=lambda refused: refused.name)
def test_a_refused_write_names_what_was_refused(world, refused):
    with pytest.raises(PermissionDenied) as raised:
        refused.write(world)
    denial = raised.value
    assert str(denial) == refused.text(world)
    assert (denial.actor, denial.action, denial.resource) == (
        ALICE,
        refused.action,
        refused.resource(world),
    )


@pytest.mark.parametrize("args", [(), ("refused",), ("refused", 403)])
def test_a_refusal_built_as_before_names_nothing(args):
    denial = PermissionDenied(*args)
    assert denial.args == args
    assert str(denial) == str(DjangoPermissionDenied(*args))
    assert (denial.actor, denial.action, denial.resource) == (None, None, None)
    assert isinstance(denial, DjangoPermissionDenied) and isinstance(denial, RebacError)
    # Nothing but the arguments: it compares, copies and pickles as it did.
    assert vars(denial) == {}


def test_what_was_refused_is_given_by_keyword_beside_the_message():
    denial = PermissionDenied("refused", actor=ALICE, action="write", resource=POST)
    assert denial.args == ("refused",) and str(denial) == "refused"
    assert (denial.actor, denial.action, denial.resource) == (ALICE, "write", POST)
    with pytest.raises(DjangoPermissionDenied) as raised:
        raise denial
    assert raised.value is denial


@pytest.mark.parametrize("named", [{}, {"actor": ALICE, "action": "delete", "resource": POST}])
@pytest.mark.parametrize(
    "carry", [copy.copy, copy.deepcopy, lambda e: pickle.loads(pickle.dumps(e))]
)
def test_a_refusal_is_copied_and_pickled_with_what_it_names(named, carry):
    carried = carry(PermissionDenied("refused", **named))
    assert type(carried) is PermissionDenied and carried.args == ("refused",)
    assert (carried.actor, carried.action, carried.resource) == (
        named.get("actor"),
        named.get("action"),
        named.get("resource"),
    )


def test_a_subclass_keeps_its_own_constructor_and_names():
    """A subclass written against 0.39.0 passes no keyword, may not call the
    base constructor, and may define one of the names itself."""

    class Coded(PermissionDenied):
        def __init__(self, code):
            self.code = code

    coded = Coded(403)
    assert (coded.code, coded.actor, coded.action, coded.resource) == (403, None, None, None)
    described = Described("refused", POST)
    assert (str(described), described.resource, described.action) == ("refused", POST, None)


class Described(PermissionDenied):
    """A subclass with a name of its own: ``resource`` is read-only here."""

    def __init__(self, message, row):
        super().__init__(message)
        self.row = row

    @property
    def resource(self):
        return self.row


class Signed(PermissionDenied):
    """A subclass whose ``actor`` is its own, and read-only."""

    @property
    def actor(self):
        return "the application"


class Refusing(Value):
    """An expression of the application's that refuses while it resolves."""

    def resolve_expression(self, *args, **kwargs):
        raise Signed("refused")


@pytest.mark.parametrize("write", ["save", "update"])
def test_a_refusal_of_another_class_raised_inside_a_gate_is_left_as_raised(world, write):
    """The gate names a refusal of the library's own that names nothing. A
    subclass keeps what it was raised with; giving it values would fail on a
    name it defines itself."""
    with pytest.raises(Signed) as raised:
        if write == "save":
            row = Post.objects.with_actor(ALICE).get(pk=world.edited.pk)
            row.body = Refusing("x")
            row.save(update_fields=["body"])
        else:
            Post.objects.with_actor(ALICE).filter(pk=world.edited.pk).update(body=Refusing("x"))
    denial = raised.value
    assert (denial.actor, denial.action, denial.resource) == ("the application", None, None)


def test_a_keyword_of_another_base_still_reaches_it():
    """A subclass may mix in a base whose constructor takes keywords; one that
    no base takes is refused as it was."""

    class Detailed(Exception):
        def __init__(self, detail=None, code=None):
            super().__init__(detail)
            self.detail, self.code = detail, code

    class Both(PermissionDenied, Detailed):
        pass

    both = Both(detail="refused", code="locked", action="publish")
    assert (both.detail, both.code, both.action, str(both)) == (
        "refused",
        "locked",
        "publish",
        "refused",
    )
    with pytest.raises(TypeError):
        PermissionDenied("refused", code="locked")


def test_a_statement_names_its_first_refused_row_by_id_compared_as_text(world):
    """As a backed edge and a cascade name theirs: ids are text, and 1000010 sorts
    before 900009."""
    with sudo(reason="test.fixture"):
        rows = [Post.objects.create(pk=pk, title="more") for pk in (900009, 1000010)]
    world.local.write_relationships(
        [RelationshipTuple(to_object_ref(row), "viewer", ALICE) for row in rows]
    )
    with pytest.raises(PermissionDenied) as raised:
        Post.objects.with_actor(ALICE).filter(pk__in=[row.pk for row in rows]).update(body="x")
    assert raised.value.resource == ObjectRef("blog/post", "1000010")


def test_an_actor_of_another_type_is_carried_as_given():
    grant = SubjectRef.of("agents/grant", "g1", "valid")
    assert PermissionDenied(actor=grant).actor is grant
