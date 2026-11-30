"""``NoActorError`` catches every error raised because no actor is in force, and each is still caught as before."""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from django.db import transaction
from django.test import RequestFactory, override_settings

import rebac
from rebac import (
    MissingActorError,
    NoActorError,
    NoActorResolvedError,
    ObjectRef,
    PermissionDenied,
    RebacError,
    RelationshipTuple,
    SubjectRef,
    backend,
    check_permission,
    require_permission,
    sudo,
    to_subject_ref,
)
from rebac.backends import reset_backend
from rebac.errors import NoActorDenied
from rebac.mcp import rebac_mcp_tool
from rebac.middleware import ActorMiddleware
from rebac.schema import parse_zed
from tests.backend_setup import install_schema
from tests.testapp.models import AuthoredPost, Folder, Post

SCHEMA_TEXT = """
definition auth/user {}
definition mcp/tool/edit_post {
    relation invoker: auth/user
    permission invoke = invoker
}
definition blog/folder {
    relation owner: auth/user
    permission read = owner
    permission write = owner
    permission delete = owner
    permission create = owner
}
definition blog/post {
    relation owner: auth/user
    permission read = owner
    permission write = owner
    permission delete = owner
    permission create = owner
}
definition blog/authoredpost {
    relation owner: auth/user
    permission read = owner
    permission write = owner
    permission delete = owner
    permission create = owner
}
"""

QUERYSET = "Queryset on Post requires an actor. Bind an actor or use sudo(reason='...')."
INSTANCE = "Post.check_access() requires an actor. Bind an actor or use sudo(reason='...')."
CASCADE = "AuthoredPost.check_access() requires an actor. Bind an actor or use sudo(reason='...')."
RELATION = (
    "rebac_select_related() loaded REBAC-bound related objects but no actor "
    "is available to check them."
)
TOOL = (
    "edit: no actor resolved for MCP tool call "
    "(set request meta 'actor_subject' or populate current_actor())."
)


@pytest.fixture(autouse=True)
def _setup_backend(db):
    reset_backend()
    install_schema(backend(), parse_zed(SCHEMA_TEXT))
    yield
    reset_backend()


@pytest.fixture
def post(db):
    """A stored post in a folder, loaded with no actor pinned."""
    with sudo(reason="test.fixture"):
        created = Post.objects.create(title="hidden", folder=Folder.objects.create(name="folder"))
        return Post.objects.get(pk=created.pk)


@pytest.fixture
def author(db):
    """A plain user row whose delete cascades to a protected row."""
    user = get_user_model().objects.create(username="author")
    with sudo(reason="test.fixture"):
        AuthoredPost.objects.create(title="authored", author=user)
    return user


def _save(post: Post) -> None:
    post.title = "changed"
    post.save()


@require_permission("read", resource_type="blog/post", resource_id="1")
def _gated() -> str:
    return "ran"


@require_permission("read", resource_type="blog/post", resource_id="1", actor_arg="actor")
def _gated_for(actor: Any = None) -> str:
    return "ran"


@rebac_mcp_tool(resource_type="mcp/tool/edit_post", action="invoke", resource_id="singleton")
def edit(body: str, ctx: object = None) -> str:
    return "ran"


def _ctx(actor_subject: str | None = None) -> SimpleNamespace:
    """A stand-in for the FastMCP context, as in ``tests/test_mcp.py``."""
    meta = {} if actor_subject is None else {"actor_subject": actor_subject}
    return SimpleNamespace(request_context=SimpleNamespace(meta=meta))


# A scoped read or write with no actor: querysets, instances, a cascaded delete.
MISSING_ACTOR: dict[str, tuple[Callable[[Post, Any], Any], str]] = {
    "queryset read": (lambda post, author: list(Post.objects.all()), QUERYSET),
    "queryset update": (lambda post, author: Post.objects.update(title="changed"), QUERYSET),
    "queryset delete": (lambda post, author: Post.objects.all().delete(), QUERYSET),
    "bulk_create": (lambda post, author: Post.objects.bulk_create([Post(title="new")]), QUERYSET),
    "instance check": (lambda post, author: post.check_access("read"), INSTANCE),
    "instance save": (lambda post, author: _save(post), INSTANCE),
    "instance delete": (lambda post, author: post.delete(), INSTANCE),
    "delete cascading to a protected row": (lambda post, author: author.delete(), CASCADE),
}

# A value that is no subject, and the decorators with no actor in scope.
NO_ACTOR_RESOLVED: dict[str, tuple[Callable[[], Any], str]] = {
    "to_subject_ref(None)": (
        lambda: to_subject_ref(None),
        "Cannot resolve None to a SubjectRef",
    ),
    "to_subject_ref(an unregistered object)": (
        lambda: to_subject_ref(object()),
        "Cannot resolve object instance to SubjectRef. Decorate the class with "
        "@rebac_subject(type=..., id_attr=...) or pass a SubjectRef directly.",
    ),
    "check_permission": (
        lambda: check_permission("read", ObjectRef("blog/post", "1")),
        "check_permission('read') called with no actor in scope",
    ),
    "require_permission": (
        _gated,
        "@require_permission('read') called with no actor in scope",
    ),
    "require_permission, actor_arg": (
        _gated_for,
        "@require_permission('read') actor_arg 'actor' resolved to None",
    ),
}


def _raises_as(operation: Callable[[], Any], *kinds: type[BaseException]) -> BaseException:
    """Run ``operation`` once per handler type; each catches it. Returns the last error.

    Each run has its own savepoint: a refused delete leaves the transaction it
    ran in unusable, as Django's collector does for any error.
    """
    assert kinds
    for kind in kinds:
        with pytest.raises(kind) as caught, transaction.atomic():
            operation()
    return caught.value


def test_the_base_is_exported_and_is_a_rebac_error() -> None:
    assert rebac.NoActorError is NoActorError
    assert "NoActorError" in rebac.__all__
    assert issubclass(NoActorError, RebacError)
    assert NoActorError.__bases__ == (RebacError,)


def test_the_three_types_share_the_base_and_keep_their_other_bases() -> None:
    assert MissingActorError.__mro__[1:3] == (NoActorError, RebacError)
    assert NoActorResolvedError.__mro__[1:3] == (NoActorError, RebacError)
    assert NoActorDenied.__bases__ == (PermissionDenied, NoActorError)
    assert issubclass(NoActorDenied, DjangoPermissionDenied)
    # They stay distinct from one another.
    assert not issubclass(MissingActorError, NoActorResolvedError)
    assert not issubclass(NoActorResolvedError, MissingActorError)


def test_no_actor_is_a_denial_only_where_it_was_one() -> None:
    """A handler of ``PermissionDenied`` catches what it caught before, and no more."""
    for error in (NoActorError, MissingActorError, NoActorResolvedError):
        assert not issubclass(error, DjangoPermissionDenied)
    assert not issubclass(PermissionDenied, NoActorError)


@pytest.mark.parametrize("name", MISSING_ACTOR)
def test_a_scoped_operation_without_an_actor(name: str, post: Post, author: Any) -> None:
    operation, message = MISSING_ACTOR[name]
    error = _raises_as(lambda: operation(post, author), NoActorError, MissingActorError, RebacError)
    assert type(error) is MissingActorError
    assert str(error) == message
    assert not isinstance(error, DjangoPermissionDenied)


def test_a_guarded_relation_read_without_an_actor_outside_strict_mode(post: Post) -> None:
    """Outside strict mode the root rows are read unscoped; the joined rows still need an actor."""
    with override_settings(REBAC_STRICT_MODE=False):
        assert list(Post.objects.all()) == [post]
        error = _raises_as(
            lambda: list(Post.objects.rebac_select_related("folder")),
            NoActorError,
            MissingActorError,
            RebacError,
        )
    assert type(error) is MissingActorError
    assert str(error) == RELATION


@pytest.mark.parametrize("name", NO_ACTOR_RESOLVED)
def test_a_value_or_a_scope_that_gives_no_subject(name: str) -> None:
    operation, message = NO_ACTOR_RESOLVED[name]
    error = _raises_as(operation, NoActorError, NoActorResolvedError, RebacError)
    assert type(error) is NoActorResolvedError
    assert str(error) == message
    assert not isinstance(error, DjangoPermissionDenied)


def test_an_mcp_tool_call_without_an_actor() -> None:
    error = _raises_as(
        lambda: edit("hi", ctx=_ctx()),
        NoActorError,
        PermissionDenied,
        DjangoPermissionDenied,
        RebacError,
    )
    assert type(error) is NoActorDenied
    assert str(error) == TOOL


def test_an_mcp_tool_call_whose_stated_actor_does_not_parse() -> None:
    """No actor resolved: the same error as for a call that states none."""
    error = _raises_as(
        lambda: edit("hi", ctx=_ctx("not a subject")), NoActorError, PermissionDenied
    )
    assert type(error) is NoActorDenied
    assert str(error) == TOOL


def test_a_denial_of_an_actor_is_not_a_no_actor_error() -> None:
    with pytest.raises(PermissionDenied) as caught:
        edit("hi", ctx=_ctx("auth/user:404"))
    assert not isinstance(caught.value, NoActorError)
    assert "auth/user:404 cannot invoke" in str(caught.value)


def _answer(operation: Callable[[], Any]) -> str:
    """What a caller can now write: one clause for "no actor", before the one for a denial."""
    try:
        operation()
    except NoActorError:
        return "no actor"
    except PermissionDenied:
        return "denied"
    return "ran"


def test_one_handler_serves_every_surface(post: Post) -> None:
    backend().write_relationships(
        [
            RelationshipTuple(
                resource=ObjectRef("mcp/tool/edit_post", "singleton"),
                relation="invoker",
                subject=SubjectRef.of("auth/user", "1"),
            )
        ]
    )
    assert _answer(lambda: list(Post.objects.all())) == "no actor"
    assert _answer(lambda: to_subject_ref(None)) == "no actor"
    assert _answer(_gated) == "no actor"
    assert _answer(lambda: edit("hi", ctx=_ctx())) == "no actor"
    assert _answer(lambda: edit("hi", ctx=_ctx("auth/user:404"))) == "denied"
    assert _answer(lambda: edit("hi", ctx=_ctx("auth/user:1"))) == "ran"


def no_actor(request: Any) -> None:
    """A resolver that declines every request."""
    return None


def test_a_request_whose_resolver_gives_no_actor_fails_at_its_first_scoped_read() -> None:
    """The middleware raises nothing itself: it installs no actor."""
    middleware = ActorMiddleware(lambda request: list(Post.objects.all()))
    with override_settings(REBAC_ACTOR_RESOLVER=f"{__name__}.no_actor"):
        error = _raises_as(
            lambda: middleware(RequestFactory().get("/")), NoActorError, MissingActorError
        )
    assert type(error) is MissingActorError
    assert str(error) == QUERYSET
