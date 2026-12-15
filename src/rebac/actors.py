"""Actor resolution: ContextVar, Subject conversion, sudo() / system_context().

The ContextVar `_current_actor` is the *ambient* actor (populated by middleware
and Celery prerun hooks). It is read-only at call sites — `set_current_actor`
should only be invoked at framework boundaries.

Per-queryset actors take strict priority over the ContextVar. See
ARCHITECTURE.md § Three actor-resolution paths.
"""

from __future__ import annotations

import builtins
import hashlib
import logging
import re
import threading
from base64 import urlsafe_b64encode
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from importlib import import_module
from typing import TYPE_CHECKING, Any, Literal

from django.contrib.auth import get_user_model

from ._id import subject_id_attr, subject_relation, type_with_prefix
from .conf import app_settings
from .errors import (
    MissingActorError,
    NoActorResolvedError,
    SudoNotAllowedError,
    SudoReasonRequiredError,
)
from .resources import model_resource_type, to_object_ref, user_subject_type
from .types import ObjectRef, SubjectRef

if TYPE_CHECKING:
    from django.db.models import Model

# ---------- ContextVar ----------

_current_actor: ContextVar[SubjectRef | None] = ContextVar("rebac_current_actor", default=None)
_sudo_state: ContextVar[dict[str, Any] | None] = ContextVar("rebac_sudo", default=None)


def current_actor() -> SubjectRef | None:
    """The ambient actor. None when no middleware / task hook has populated it.

    Note: ``None`` means "the resolver chain has not run for this scope" — a
    framework error, distinct from "the request is unauthenticated." An
    unauthenticated request is represented by the anonymous SubjectRef
    (:data:`ANONYMOUS_ACTOR`); the default resolver returns it for any
    request whose ``user.is_authenticated`` is False. See
    :func:`is_anonymous_actor`.
    """
    return _current_actor.get()


def set_current_actor(actor: SubjectRef | None) -> None:
    """Mutate the ambient actor.

    Call only at framework boundaries (middleware, Celery prerun, MCP entry).
    Application code should pass the actor through the queryset, not via this.
    """
    _current_actor.set(actor)


# ---------- Anonymous subject ----------
#
# The "anonymous actor" is a real SubjectRef with a stable, settings-driven
# subject_type (``REBAC_ANONYMOUS_TYPE``, default ``"auth/anonymous"``) and
# subject_id ``"*"``. Schemas reference it two ways:
#
#   relation public: auth/anonymous:*        // wildcard subject in a relation type union
#   permission read = viewer + anonymous     // bare schema keyword in a permission expression
#
# Both match the same subject at check time. The default resolver returns
# this SubjectRef for unauthenticated requests so anonymous-readable
# permissions evaluate correctly without callers having to construct it.


def anonymous_actor() -> SubjectRef:
    """The canonical anonymous SubjectRef built from ``REBAC_ANONYMOUS_TYPE``.

    Prefer this over :data:`ANONYMOUS_ACTOR` in code that may run after the
    consumer overrides ``REBAC_ANONYMOUS_TYPE`` — this function reads the
    current setting each call.
    """
    return SubjectRef.of(type_with_prefix(app_settings.REBAC_ANONYMOUS_TYPE), "*")


# Module-level convenience constant. Uses the default ``REBAC_ANONYMOUS_TYPE``
# and no ``REBAC_TYPE_PREFIX`` at import time, so it is only the anonymous actor
# (per :func:`is_anonymous_actor`) in deployments that keep both defaults;
# consumers that override either setting must call :func:`anonymous_actor`.
ANONYMOUS_ACTOR: SubjectRef = SubjectRef.of("auth/anonymous", "*")


def is_anonymous_actor(subject: SubjectRef | None) -> bool:
    """Return True if ``subject`` is the anonymous SubjectRef.

    Reads ``REBAC_ANONYMOUS_TYPE`` so consumer-overridden subject types are
    honoured. Returns False for ``None`` — that's "resolver did not run",
    not "anonymous" (see :func:`current_actor`).
    """
    if subject is None:
        return False
    return (
        subject.subject_type == type_with_prefix(app_settings.REBAC_ANONYMOUS_TYPE)
        and subject.subject_id == "*"
        and not subject.optional_relation
    )


def is_sudo() -> bool:
    return _sudo_state.get() is not None


def enforcing() -> bool:
    """Whether permissions are enforced: ``REBAC_ENABLED``, ``True`` by default.

    ``False`` is not a bypass block. Nothing is being bypassed for a reason
    that could be audited: the deployment has no enforcement at all.
    """
    return bool(app_settings.REBAC_ENABLED)


def bypassing() -> bool:
    """Whether the ambient state decides for the caller: a sudo block, or no enforcement."""
    return is_sudo() or not enforcing()


def current_sudo_reason() -> str | None:
    state = _sudo_state.get()
    return None if state is None else state.get("reason")


def resolve(
    *,
    pinned_actor: SubjectRef | None = None,
    pinned_sudo: bool | None = None,
    mode: Literal["row", "relation", "ambient"],
    strict: bool,
    subject_label: str,
    fail_closed: bool = False,
) -> tuple[SubjectRef | None, bool]:
    """Resolve local and ambient authority as ``(actor, bypass)``, auditing nothing.

    Row mode honors both pins. Relation mode keeps a carrying actor but ignores
    a sudo pin; ambient mode ignores both pins. Every mode then takes ambient
    sudo, then the ambient actor. With neither, ``fail_closed`` answers
    ``(None, False)``; otherwise strict mode raises for a strict call and
    answers ``(None, False)`` for an observer, and non-strict mode falls
    through unscoped.

    With ``REBAC_ENABLED = False`` identity still resolves: the pinned actor
    for row/relation mode, then the ambient actor, with bypass always True.
    Sudo changes enforcement, not who is asking, in this mode.
    """
    if not enforcing():
        actor = pinned_actor if mode != "ambient" and pinned_actor is not None else current_actor()
        return actor, True
    if mode == "row" and pinned_sudo:
        return None, True
    if mode != "ambient" and pinned_actor is not None:
        return pinned_actor, False
    if is_sudo():
        return None, True
    actor = current_actor()
    if actor is not None:
        return actor, False
    if fail_closed:
        return None, False
    if strict and app_settings.REBAC_STRICT_MODE:
        raise MissingActorError(
            f"{subject_label} requires an actor. Bind an actor or use sudo(reason='...')."
        )
    if app_settings.REBAC_STRICT_MODE:
        return None, False
    return None, True


def require_sudo_allowed(
    reason: str | None, *, allow_when_disabled: bool = False, required: bool = False
) -> None:
    """Validate a public bypass before its state changes."""
    if not allow_when_disabled and not app_settings.REBAC_ALLOW_SUDO:
        raise SudoNotAllowedError("sudo() denied: REBAC_ALLOW_SUDO is False")
    if required and not (reason and reason.strip()):
        raise SudoReasonRequiredError("A nonblank reason is required")
    if app_settings.REBAC_REQUIRE_SUDO_REASON and not reason:
        raise SudoReasonRequiredError("sudo() requires reason= when REBAC_REQUIRE_SUDO_REASON=True")


# ---------- Subject conversion ----------


ActorLike = SubjectRef | Any
"""Anything resolvable to a `SubjectRef`.

Concretely accepts:
  - `SubjectRef` (passed through)
  - A REBAC-bound Django model (type/id from its object identity and an optional
    `Meta.rebac_subject_relation`)
  - Legacy Django `User` instance (→ configured user type/id)
  - Legacy Django `Group` instance (→ configured group type/id `#member`)
  - Any class decorated with `@rebac_subject(...)` (→ `<type>:<id_attr_value>`)
"""


_subject_registry: dict[type, tuple[str, str]] = {}
"""Mapping `cls -> (rebac_type, id_attr)` populated by `@rebac_subject`."""


def model_can_resolve_subject(model_cls: type[Any]) -> bool:
    """Whether instances of ``model_cls`` can use the canonical subject resolver.

    This is the non-raising class-level preflight for global lifecycle hooks.
    It deliberately shares the resolver's owning metadata instead of trying to
    resolve an instance or maintaining a second registry.

    Co-maintained with :func:`to_subject_ref`: the branches below mirror the
    resolver's dispatch (resource type, User/Group, registered subject).
    Adding a subject category there without adding it here silently disables
    delete-time relationship cleanup for that category.

    This preflight is **class-only**: pass a concrete model class such as a
    signal's ``sender`` or ``queryset.model``. Never pass ``type()`` of an
    object that may be a ``SimpleLazyObject``; that is the wrapper class and
    would answer ``False`` for a user the resolver handles. The resolver
    accepts instances, lazy wrappers included.
    """
    from django.contrib.auth.models import Group

    if model_resource_type(model_cls):
        return True
    if issubclass(model_cls, (get_user_model(), Group)):
        return True
    return any(issubclass(model_cls, registered) for registered in _subject_registry)


def rebac_subject(*, type: str, id_attr: str = "pk") -> Callable[[type], type]:
    """Decorator: register a class as a subject type.

    Example:
        @rebac_subject(type="auth/apikey", id_attr="public_id")
        class ApiKey: ...
    """
    rebac_type = type
    rebac_id_attr = id_attr

    def _decorator(cls: builtins.type) -> builtins.type:
        _subject_registry[cls] = (rebac_type, rebac_id_attr)
        from django.db.models import Model

        if issubclass(cls, Model):
            from .signals import connect_subject_model

            connect_subject_model(cls)
        return cls

    return _decorator


def model_identities(model: type[Model], instance: Model) -> set[ObjectRef]:
    """The resource and subject identities one Django model view gives ``instance``.

    A model registered as a resource names the row by ``to_object_ref``; a
    model that resolves subjects names it by ``to_subject_ref``. A multi-table
    row has one view per model class; callers ask each view they retire.
    """

    identities: set[ObjectRef] = set()
    if model_resource_type(model):
        identities.add(to_object_ref(instance))
    if model_can_resolve_subject(model):
        try:
            identities.add(to_subject_ref(instance).object)
        except NoActorResolvedError:
            pass
    return identities


def to_subject_ref(actor: ActorLike) -> SubjectRef:
    """Resolve `actor` to a `SubjectRef`. Raises `NoActorResolvedError`.

    Django's ``AnonymousUser`` resolves to the anonymous SubjectRef
    (``REBAC_ANONYMOUS_TYPE:*``) — see :func:`is_anonymous_actor`. Passing
    raw ``None`` is a framework error (the resolver chain failed) and still
    raises.

    Co-maintained with :func:`model_can_resolve_subject`: every model
    branch added here (resource type, User/Group, registered subject) needs
    its non-raising counterpart there, or delete-time cleanup skips it. This
    resolver dispatches on the instance (``actor._meta``), so Django's
    ``SimpleLazyObject`` wrappers resolve to the wrapped model; the preflight
    dispatches on a concrete model class.
    """
    # Imported inside the function, not at module top: ``actors`` is
    # imported during ``INSTALLED_APPS`` boot (via ``rebac/__init__``),
    # and ``django.contrib.auth.models`` cannot be imported until the
    # app registry is ready (AppRegistryNotReady otherwise).
    from django.contrib.auth.models import AnonymousUser, Group

    if actor is None:
        raise NoActorResolvedError("Cannot resolve None to a SubjectRef")
    if isinstance(actor, SubjectRef):
        return actor

    # AnonymousUser inherits from ``object``, not the swappable user model,
    # so it bypasses the isinstance(user_model) check below. Handle it
    # explicitly first — anonymous reads are a first-class authorization
    # path, not an error.
    if isinstance(actor, AnonymousUser):
        return anonymous_actor()

    user_model = get_user_model()
    if isinstance(actor, user_model):
        # Strict-by-default (CLAUDE.md § 3): a user-model instance with
        # ``is_authenticated == False`` is almost always a programming bug
        # (forgot to save, deleted user re-used, mid-test fixture). Anonymous
        # has a dedicated singleton (``AnonymousUser``) — silently downgrading
        # to it would mask the bug class the strict posture is meant to
        # surface. The request-path resolver (:func:`default_resolver`)
        # remains the fail-safe via its ``except NoActorResolvedError`` path.
        if actor.pk is None or not getattr(actor, "is_authenticated", False):
            raise NoActorResolvedError(
                f"{actor.__class__.__name__} instance is unsaved or has is_authenticated=False. "
                "Pass AnonymousUser explicitly for the anonymous actor, or "
                "save/load a real user row."
            )
        if model_resource_type(user_model):
            _require_resource_id(actor)
            resource = to_object_ref(actor)
            return SubjectRef(resource, subject_relation(user_model))
        attr = subject_id_attr(user_model)
        return SubjectRef.of(user_subject_type(), _principal_id(actor, attr))

    if model_resource_type(actor):
        if actor.pk is None:
            # A principal must be a persisted row, as for the User branch;
            # an unsaved instance would otherwise resolve to the id "None".
            raise NoActorResolvedError(
                f"{actor.__class__.__name__} instance is unsaved; "
                "save it before using it as a subject."
            )
        _require_resource_id(actor)
        resource = to_object_ref(actor)
        return SubjectRef(resource, subject_relation(actor))

    if isinstance(actor, Group):
        attr = subject_id_attr(Group)
        return SubjectRef.of(
            type_with_prefix(app_settings.REBAC_GROUP_TYPE), _principal_id(actor, attr), "member"
        )

    # @rebac_subject-registered?
    for cls, (type_, id_attr) in _subject_registry.items():
        if isinstance(actor, cls):
            return SubjectRef.of(type_with_prefix(type_), _principal_id(actor, id_attr))

    raise NoActorResolvedError(
        f"Cannot resolve {actor.__class__.__name__} instance to SubjectRef. "
        f"Decorate the class with @rebac_subject(type=..., id_attr=...) "
        f"or pass a SubjectRef directly."
    )


def _require_resource_id(actor: Any) -> None:
    """Refuse a model-owned principal whose resource id is unset, as ``_principal_id`` does.

    ``to_object_ref`` raises ``TypeError`` for it, which the request resolvers do not
    take as "no actor"; an identity attribute that does not exist is still its error.
    """
    from ._id import resource_id_attr
    from .resources import _resolve_dotted

    attr = resource_id_attr(actor)
    try:
        value = _resolve_dotted(actor, attr)
    except AttributeError:
        return
    if value is None or (isinstance(value, str) and not value):
        raise NoActorResolvedError(
            f"{actor.__class__.__name__} instance has no {attr}; "
            "save it before using it as a subject."
        )


def _principal_id(actor: Any, attr: str) -> str:
    """The wire id of a principal resolved from an instance.

    An unset id (``None`` or empty) is refused, as an unsaved principal is:
    ``str()`` would turn ``None`` into the id ``"None"``.
    """
    value = getattr(actor, attr)
    if value is None or value == "":
        raise NoActorResolvedError(
            f"{actor.__class__.__name__} instance has no {attr}; "
            "save it before using it as a subject."
        )
    return str(value)


def grant_subject_ref(agent: Any, on_behalf_of: Any | None) -> SubjectRef:
    """Build a Grant subject for `agent` acting on behalf of `on_behalf_of`.

    Resolve the agent and user through ``to_subject_ref`` and construct a
    deterministic ``agents/grant:v2_<digest>#valid`` subject. The
    application owns the compatible ``valid`` relation and grant relationships;
    this helper neither registers a grant type nor creates its permissions.

    For persisted grants, configure ``REBAC_ACTOR_RESOLVER`` to resolve trusted
    request context to the grant's canonical ``SubjectRef``.
    """
    agent_ref = to_subject_ref(agent)
    if on_behalf_of is None:
        # Standalone agent run — no user-grant intersection.
        return agent_ref
    user_ref = to_subject_ref(on_behalf_of)
    parts = (
        user_ref.subject_type,
        user_ref.subject_id,
        agent_ref.subject_type,
        agent_ref.subject_id,
    )
    encoded = b"".join(
        len(raw).to_bytes(4, "big") + raw for raw in (part.encode("utf-8") for part in parts)
    )
    grant_id = "v2_" + urlsafe_b64encode(hashlib.sha256(encoded).digest()).decode("ascii").rstrip(
        "="
    )
    if len(grant_id) > 64 or re.fullmatch(r"[A-Za-z0-9/_|=+\-]+", grant_id) is None:
        raise ValueError("Generated grant ID exceeds the storage or SpiceDB object-ID contract")
    return SubjectRef(
        object=ObjectRef(type_with_prefix("agents/grant"), grant_id),
        optional_relation="valid",
    )


# ---------- sudo / system_context ----------


@contextmanager
def actor_context(actor: ActorLike) -> Iterator[None]:
    """Block-scoped ambient actor. Usually you want `.with_actor(actor)` on a
    queryset instead — this is for non-queryset code paths (manual checks).
    """
    ref = to_subject_ref(actor) if not isinstance(actor, SubjectRef) else actor
    token = _current_actor.set(ref)
    try:
        yield
    finally:
        _current_actor.reset(token)


@contextmanager
def _as_actor_only(actor: SubjectRef) -> Iterator[None]:
    """Read as ``actor`` with no ambient bypass in effect, for the block.

    The engine's own use: a validation step for a save the gates refused runs
    Django's checks under the actor's scope alone, so an ambient ``sudo()``
    cannot answer for rows the actor may not read. Nothing is audited: no
    bypass takes effect.
    """
    actor_token = _current_actor.set(actor)
    sudo_token = _sudo_state.set(None)
    try:
        yield
    finally:
        _sudo_state.reset(sudo_token)
        _current_actor.reset(actor_token)


@contextmanager
def _bypass_unaudited(reason: str) -> Iterator[None]:
    """An engine-internal bypass that shares its owner's audit entry.

    Validation uses authority already held by the insertion or instance;
    its owner audits it once. Inside a ``SaveCheck`` rehearsal, a new audit
    row would be rolled back, so the real save retains responsibility for it.
    """
    token = _sudo_state.set({"reason": reason})
    try:
        yield
    finally:
        _sudo_state.reset(token)


def _install_sudo_state(
    reason: str | None, *, allow_when_disabled: bool
) -> tuple[Any, dict[str, Any], SubjectRef | None]:
    """Validate once and install the sudo ContextVar slot.

    Shared between :func:`_sudo_state_context` and
    :func:`_asudo_state_context`. Returns the reset token, the state
    dict (used by the caller to pass ``reason`` into the audit emit),
    and the ambient actor captured at sudo entry — that's the subject
    the bypass is being applied "as". For v1 origin == actor (no
    impersonation chain plumbed yet); see audit.emit for the
    column-level TODO.
    """
    require_sudo_allowed(reason, allow_when_disabled=allow_when_disabled)
    state = {"reason": reason or ""}
    token = _sudo_state.set(state)
    return token, state, _current_actor.get()


@contextmanager
def _sudo_state_context(
    *, reason: str | None = None, allow_when_disabled: bool = False
) -> Iterator[None]:
    """Install the ambient bypass state and emit an audit row when REBAC_AUDIT_BYPASSES is on."""
    token, state, bypass_actor = _install_sudo_state(
        reason, allow_when_disabled=allow_when_disabled
    )
    try:
        from .audit import emit_bypass

        # Write now so callers inside the block can inspect the audit row.
        # Durability still follows the enclosing transaction.
        emit_bypass(state["reason"], actor=bypass_actor)
        yield
    finally:
        _sudo_state.reset(token)


@contextmanager
def sudo(*, reason: str | None = None) -> Iterator[None]:
    """Bypass REBAC checks for an explicitly enabled elevated request path.

    `reason` is mandatory unless `REBAC_REQUIRE_SUDO_REASON = False`.

    Async callers should prefer :func:`asudo`, which awaits the audit
    write on the event loop rather than hopping to a worker thread.
    """
    with _sudo_state_context(reason=reason):
        yield


@asynccontextmanager
async def _asudo_state_context(
    *, reason: str | None = None, allow_when_disabled: bool = False
) -> AsyncIterator[None]:
    """Async mirror of :func:`_sudo_state_context`.

    Sets the same ContextVar slot and, when opted in, emits the same audit row, but
    awaits :func:`rebac.audit.aemit` so the INSERT runs on the loop
    instead of through the sync ``Model.objects.create`` /
    worker-thread fallback in :func:`_sudo_state_context`.
    """
    token, state, bypass_actor = _install_sudo_state(
        reason, allow_when_disabled=allow_when_disabled
    )
    try:
        from .audit import aemit_bypass

        await aemit_bypass(state["reason"], actor=bypass_actor)
        yield
    finally:
        _sudo_state.reset(token)


@asynccontextmanager
async def asudo(*, reason: str | None = None) -> AsyncIterator[None]:
    """Async :func:`sudo`. Use in ``async def`` views / middleware / tasks.

    Same semantics as :func:`sudo` — installs the bypass state and
    emits a ``KIND_SUDO_BYPASS`` row when ``REBAC_AUDIT_BYPASSES`` is on — but awaits the audit
    write so it never crosses the sync/async boundary.
    """
    async with _asudo_state_context(reason=reason):
        yield


@contextmanager
def system_context(*, reason: str | None = None) -> Iterator[None]:
    """Bypass REBAC checks for framework-owned jobs outside a request.

    System tasks such as migrations, asset loaders, and fixture seeders
    still need a bypass even when deployments disable raw
    request-path `sudo()`. Audit rows follow `REBAC_AUDIT_BYPASSES`.
    """
    with _sudo_state_context(reason=reason, allow_when_disabled=True):
        yield


@asynccontextmanager
async def asystem_context(*, reason: str | None = None) -> AsyncIterator[None]:
    """Async :func:`system_context`. Same audit guarantees, on the loop."""
    async with _asudo_state_context(reason=reason, allow_when_disabled=True):
        yield


# ---------- Default resolver ----------


def default_resolver(request: Any) -> SubjectRef | None:
    """Default `request → SubjectRef` resolver. Used by `ActorMiddleware`.

    Override via `REBAC_ACTOR_RESOLVER = "myapp.path.to.resolver"`.

    Resolution outcomes:

    - Authenticated user → ``SubjectRef`` for that user
      (``to_subject_ref(request.user)``).
    - Unauthenticated or missing ``request.user`` → the anonymous SubjectRef
      (``REBAC_ANONYMOUS_TYPE:*``). Schemas with ``permission read = ... +
      anonymous`` (or wildcard relations like ``viewer: auth/anonymous:*``)
      match this subject.
    - Authenticated user that fails ``to_subject_ref`` (e.g. an unregistered
      subject class) → the anonymous SubjectRef, as a fail-safe.

    The return type is ``SubjectRef | None`` so a custom resolver may
    return ``None`` to signal "no resolution attempted" — distinct from
    "anonymous resolved". The default resolver itself never returns
    ``None``; missing / unauthenticated users collapse to the anonymous
    SubjectRef.
    """
    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return anonymous_actor()
    try:
        return to_subject_ref(user)
    except NoActorResolvedError as exc:
        _log_served_as_anonymous(user, exc)
        return anonymous_actor()


_served_as_anonymous: set[tuple[str, str]] = set()
_served_as_anonymous_lock = threading.Lock()


def _log_served_as_anonymous(user: Any, exc: NoActorResolvedError) -> None:
    """Warn once per user type and reason that an authenticated user is served as anonymous.

    The reason is the resolver's message, which names the class and the identity
    attribute, never a value of either: nothing that identifies the user is logged.
    """
    meta = getattr(user, "_meta", None)
    label = meta.label if meta is not None else type(user).__name__
    key = (label, str(exc))
    with _served_as_anonymous_lock:
        if key in _served_as_anonymous:
            return
        _served_as_anonymous.add(key)
    logging.getLogger("rebac").warning(
        "An authenticated %s is served as the anonymous actor: %s", label, exc
    )


def get_actor_resolver() -> Callable[[Any], SubjectRef | None | Awaitable[SubjectRef | None]]:
    """Look up the actor resolver from settings."""
    path = app_settings.REBAC_ACTOR_RESOLVER
    module_path, _, attr = path.rpartition(".")
    module = import_module(module_path)
    resolver: Callable[[Any], SubjectRef | None | Awaitable[SubjectRef | None]] = getattr(
        module, attr
    )
    return resolver


# ---------- Composing custom resolvers ----------


def chain_resolvers(
    *resolvers: Callable[[Any], SubjectRef | None],
    terminal: Callable[[Any], SubjectRef | None] | None = default_resolver,
) -> Callable[[Any], SubjectRef | None]:
    """Compose actor resolvers; first non-``None`` result wins.

    Tries each `resolver` in order and returns the first non-``None``
    :class:`SubjectRef`. If every supplied resolver declines, falls
    through to `terminal` (default: :func:`default_resolver`). Pass
    ``terminal=None`` to disable the fallback — the composed resolver
    then returns ``None`` when every supplied resolver declines.
    :class:`~rebac.middleware.ActorMiddleware` then installs no actor, and
    in strict mode the request's first scoped read raises
    :class:`~rebac.errors.MissingActorError`.

    Typical use: a downstream addon stacks alternative credential paths
    (bearer-token → API key, service-token header → service account,
    …) in front of the default user/anonymous resolution::

        from rebac.actors import bearer_token, chain_resolvers


        def _api_key_resolver(request):
            token = bearer_token(request)
            if not token:
                return None
            key = ApiKey.objects.filter(token_hash=hash(token)).first()
            return key.as_subject_ref() if key else None


        resolve = chain_resolvers(_api_key_resolver)

        # In settings.py:
        REBAC_ACTOR_RESOLVER = "myapp.actors.resolve"

    Assign the result to a module-level name and reference it by
    dotted-path from ``REBAC_ACTOR_RESOLVER``; the setting machinery
    resolves the name via ``importlib.import_module``, not via pickle,
    so the composed inner closure never needs to round-trip through
    ``pickle.dumps``.
    """

    chain = tuple(resolvers)

    def chained(request: Any) -> SubjectRef | None:
        for resolver in chain:
            ref = resolver(request)
            if ref is not None:
                return ref
        if terminal is None:
            return None
        return terminal(request)

    return chained


def bearer_token(request: Any) -> str:
    """Extract ``Bearer <token>`` value from an HTTP Authorization header.

    Reads ``request.META["HTTP_AUTHORIZATION"]`` — the standard Django
    :class:`~django.http.HttpRequest` shape, also produced by DRF and
    Strawberry's Django integration. The scheme match is
    case-insensitive per RFC 7235; the returned token is stripped of
    surrounding whitespace.

    Returns an empty string when no Bearer credential is present, so
    callers can short-circuit on falsiness without distinguishing
    "no header" from "wrong scheme" from "empty value"::

        token = bearer_token(request)
        if not token:
            return None
        ...

    Pair with :func:`chain_resolvers` to build credential-aware actor
    resolvers without re-deriving the header parse at every call site.
    """

    meta = getattr(request, "META", None)
    if not isinstance(meta, dict):
        return ""
    header = meta.get("HTTP_AUTHORIZATION", "")
    if not isinstance(header, str):
        return ""
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer":
        return ""
    return value.strip()
