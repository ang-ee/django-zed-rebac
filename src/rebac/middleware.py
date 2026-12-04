"""ActorMiddleware — starts anonymous, then installs the resolved view identity.

Also brackets each request with an evaluator scope
(per-request permission check cache) and a Zookie scope (write-then-read
freshness propagation, with optional cross-request transport via header
or session).

Dual-mode (sync + async)
------------------------

The middleware advertises both ``sync_capable`` and ``async_capable``
to Django and dispatches on the type of ``get_response`` it receives.
When mounted in a pure-async middleware stack (ASGI), Django passes a
coroutine ``get_response`` and the middleware awaits it directly via
:meth:`__acall__`. Synchronous actor resolution runs in a worker thread
because Django's lazy ``request.user`` can perform database IO. No
``async_to_sync`` bridge wraps the response, and ``asyncio.CancelledError`` on client disconnect
propagates as a single frame instead of the chained traceback the
sync-only path produces. When mounted in a sync (WSGI) stack the
:meth:`__call__` path runs as before.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from asgiref.sync import async_to_sync, iscoroutinefunction, markcoroutinefunction

from .actors import (
    _current_actor,
    _sudo_state,
    anonymous_actor,
    enforcing,
    get_actor_resolver,
    sudo,
    to_subject_ref,
)
from .conf import app_settings
from .consistency import current_zookie, zookie_scope
from .evaluator import evaluator_scope
from .types import SubjectRef, Zookie

# None outside middleware; the pair caches the authenticated request's resolver
# answer. ContextVar replacement (not a mutable request holder) follows Django's
# native sync_to_async/async_to_sync context propagation in both directions.
_request_identity: ContextVar[tuple[Any, SubjectRef | None] | None] = ContextVar(
    "rebac_request_identity", default=None
)


@contextmanager
def _request_scope() -> Iterator[None]:
    actor_token = _current_actor.set(anonymous_actor())
    sudo_token = _sudo_state.set(None)
    identity_token = _request_identity.set((None, None))
    try:
        yield
    finally:
        _request_identity.reset(identity_token)
        _sudo_state.reset(sudo_token)
        _current_actor.reset(actor_token)


def _resolve_actor(request: Any) -> SubjectRef | None:
    """Resolve in Django's synchronous view/permission hook, including awaitables."""
    result = get_actor_resolver()(request)
    if inspect.isawaitable(result):

        async def resolved() -> SubjectRef | None:
            return await result

        return async_to_sync(resolved)()
    return result


def _install_actor(request: Any, actor: SubjectRef | None) -> None:
    """Install until the middleware's owning frame resets its tokens."""
    _current_actor.set(actor)
    _sudo_state.set(None)
    _request_identity.set((request, actor))
    if ActorMiddleware._should_sudo(request, actor):
        # Audit through public sudo. Enter and exit on this thread: retaining a
        # context-manager token across an ASGI thread boundary cannot be reset.
        # Only its already-audited state lives until the middleware's reset.
        with sudo(reason="superuser-bypass"):
            bypass = _sudo_state.get()
        _sudo_state.set(bypass)


class ActorMiddleware:
    """Starts each request with the anonymous actor and no sudo, then resolves
    its view identity into the `current_actor()` ContextVar. Also
    opens per-request evaluator + Zookie scopes, handles the superuser
    bypass, and (opt-in) rehydrates / persists a Zookie via header or
    session transport.

    Resolution starts in process_view for ordinary Django views. DRF and
    opaque wrappers remain anonymous; a DRF permission hook installs the
    configured resolver's identity after authentication.

    Add to MIDDLEWARE *after* the middleware named by
    ``REBAC_AUTHENTICATION_MIDDLEWARE``.

    Resolver
    --------

    The middleware calls ``REBAC_ACTOR_RESOLVER`` (default
    ``rebac.actors.default_resolver``) to translate the request into a
    :class:`SubjectRef`. The default resolver returns the canonical
    anonymous SubjectRef (``REBAC_ANONYMOUS_TYPE:*``) for any request
    whose ``user.is_authenticated`` is False, so downstream checks
    against ``permission read = ... + anonymous`` evaluate correctly
    without callers having to construct the subject.

    The resolver is looked up per request via ``get_actor_resolver()``.
    The cost is one ``sys.modules`` lookup + ``getattr`` per request —
    cheap enough that adding signal-based cache invalidation is more
    complexity than the saving justifies. ``app_settings`` already
    invalidates its own cache on ``setting_changed``, so ``override_settings``
    in tests works without any extra plumbing here.

    Per-request evaluator + Zookie
    -------------------------------

    Each request is bracketed in :func:`rebac.evaluator.evaluator_scope`
    (caches ``check_access`` + ``accessible`` results per
    ``(subject, action, resource_or_type, context)`` key) and
    :func:`rebac.consistency.zookie_scope` (records post-write Zookies
    so subsequent reads upgrade to ``at_least_as_fresh``). Both ride on
    ContextVars; async tasks and Celery workers each see their own
    slot.

    Cross-request Zookie transport
    ------------------------------

    Controlled by ``REBAC_ZOOKIE_TRANSPORT``:

    - ``"none"`` (default) — single-request scope only.
    - ``"header"`` — request reads ``REBAC_ZOOKIE_HEADER_NAME`` (default
      ``X-Rebac-Zookie``) and seeds the scope; response writes the
      latest Zookie back under the same header. The natural SPA / JWT
      fit; both client and server are stateless.
    - ``"session"`` — write persists into ``request.session`` under
      ``REBAC_ZOOKIE_SESSION_KEY`` (default ``_rebac_zookie``);
      subsequent requests in the same session rehydrate. Requires
      ``django.contrib.sessions`` (system check ``rebac.W006``).

    Superuser bypass
    ----------------

    When ``REBAC_SUPERUSER_BYPASS`` and ``REBAC_ALLOW_SUDO`` are both
    True (the defaults) and the resolver returns the active superuser's own
    subject, the resolved view scope runs inside a
    ``sudo(reason="superuser-bypass")`` bracket. This mirrors the bypass that
    ``rebac.backends.auth.RebacBackend.has_perm`` already applies to
    ``user.has_perm(perm, obj)`` checks, but at the QuerySet layer:
    ``Model.objects.all()`` returns every row. Explicit
    ``Model.objects.with_actor(superuser)`` remains scoped to that actor.

    Routing through the public ``sudo()`` context manager means each
    superuser request emits a ``KIND_SUDO_BYPASS`` audit row — that's
    the auditability cost of the elevated scope. Tenants that want to
    suppress the bypass (and therefore the audit volume) flip
    ``REBAC_SUPERUSER_BYPASS = False``; tenants that disable sudo
    globally (``REBAC_ALLOW_SUDO = False``) get neither bypass nor
    audit row, which is the right fail-closed behaviour.
    """

    sync_capable = True
    async_capable = True

    def __init__(self, get_response: Callable[[Any], Any]) -> None:
        self.get_response = get_response
        # Detect once at install time. If Django wired us up with a
        # coroutine ``get_response``, mark our instance callable so
        # Django treats __call__ as awaitable and skips the
        # ``async_to_sync`` bridge — that's the whole point of going
        # dual-mode: collapse the sync↔async sandwich into one frame.
        self._async_mode = iscoroutinefunction(get_response)
        if self._async_mode:
            markcoroutinefunction(self)

    def __call__(self, request: Any) -> Any:
        if self._async_mode:
            return self.__acall__(request)
        if not enforcing():
            return self.get_response(request)
        with _request_scope(), evaluator_scope():
            with zookie_scope(initial=self._rehydrate_zookie(request)):
                response = self.get_response(request)
                self._persist_zookie(request, response)
                return response

    async def __acall__(self, request: Any) -> Any:
        """Django adapts process_view and synchronous DRF hooks to its worker."""
        if not enforcing():
            return await self.get_response(request)
        with _request_scope(), evaluator_scope():
            with zookie_scope(initial=await self._arehydrate_zookie(request)):
                response = await self.get_response(request)
                await self._apersist_zookie(request, response)
                return response

    def process_view(self, request: Any, view_func: Any, view_args: Any, view_kwargs: Any) -> None:
        if not enforcing():
            return
        from importlib.util import find_spec

        from ._view_boundary import drf_view_class, view_boundary

        if find_spec("rest_framework") is None:
            _install_actor(request, _resolve_actor(request))
            return
        # Never resolve the Django session user for a DRF callback. This hook
        # precedes even custom dispatch/authentication and runs once per request.
        callback, opaque = view_boundary(view_func)
        if opaque or drf_view_class(callback) is not None:
            _current_actor.set(anonymous_actor())
            _sudo_state.set(None)
            return
        _install_actor(request, _resolve_actor(request))

    @staticmethod
    def _should_sudo(request: Any, actor_ref: Any) -> bool:
        """Whether the superuser bypass applies for this request."""
        user = getattr(request, "user", None)
        return bool(
            app_settings.REBAC_SUPERUSER_BYPASS
            and app_settings.REBAC_ALLOW_SUDO
            and user is not None
            and getattr(user, "is_active", False)
            and getattr(user, "is_superuser", False)
            and ActorMiddleware._is_own_superuser_actor(actor_ref, user)
        )

    @staticmethod
    def _is_own_superuser_actor(actor_ref: Any, user: Any) -> bool:
        from .errors import NoActorResolvedError

        try:
            return bool(actor_ref == to_subject_ref(user))
        except NoActorResolvedError, TypeError:
            return False

    # ---------- Zookie transport plumbing (opt-in) ----------

    def _rehydrate_zookie(self, request: Any) -> Zookie | None:
        """Pull a previously-emitted Zookie out of the request, if any.

        ``"none"`` transport returns ``None`` (single-request scope).
        Header transport reads the configured header; malformed values
        are treated as absent (don't crash request handling on a
        client-supplied bad token). Session transport reads the
        configured session key.
        """
        transport = app_settings.REBAC_ZOOKIE_TRANSPORT
        if transport == "none":
            return None
        if transport == "header":
            header_name = self._header_meta_key()
            raw = request.META.get(header_name)
            if not raw:
                return None
            return _safe_parse_zookie(raw)
        if transport == "session":
            session = getattr(request, "session", None)
            if session is None:
                return None
            raw = session.get(app_settings.REBAC_ZOOKIE_SESSION_KEY)
            if not raw:
                return None
            return _safe_parse_zookie(raw)
        return None

    def _persist_zookie(self, request: Any, response: Any) -> None:
        """Write the in-scope Zookie back to the configured transport.

        No-op when ``"none"``, or when no Zookie was recorded during the
        request (read-only requests stay invisible to the transport).
        """
        transport = app_settings.REBAC_ZOOKIE_TRANSPORT
        if transport == "none":
            return
        zookie = current_zookie()
        if zookie is None:
            return
        if transport == "header":
            response[app_settings.REBAC_ZOOKIE_HEADER_NAME] = str(zookie)
        elif transport == "session":
            session = getattr(request, "session", None)
            if session is not None:
                session[app_settings.REBAC_ZOOKIE_SESSION_KEY] = str(zookie)

    # ---------- Async variants used by __acall__ ----------

    async def _arehydrate_zookie(self, request: Any) -> Zookie | None:
        """Async-safe Zookie rehydration.

        Header transport never touches the DB (``request.META`` is an
        in-memory dict), so it short-circuits to the sync read. Session
        transport uses ``session.aget`` so the lazy session load happens
        on the event loop rather than via a sync DB call.
        """
        transport = app_settings.REBAC_ZOOKIE_TRANSPORT
        if transport == "none":
            return None
        if transport == "header":
            return self._rehydrate_zookie(request)
        if transport == "session":
            session = getattr(request, "session", None)
            if session is None:
                return None
            raw = await _session_aget(session, app_settings.REBAC_ZOOKIE_SESSION_KEY)
            if not raw:
                return None
            return _safe_parse_zookie(raw)
        return None

    async def _apersist_zookie(self, request: Any, response: Any) -> None:
        """Async-safe Zookie persistence — mirror of :meth:`_persist_zookie`."""
        transport = app_settings.REBAC_ZOOKIE_TRANSPORT
        if transport == "none":
            return
        zookie = current_zookie()
        if zookie is None:
            return
        if transport == "header":
            # Response headers are an in-memory mapping (HttpResponseBase
            # exposes both sync ``__setitem__`` and ``headers[...] = ...``);
            # no DB hit, no need for an async variant.
            response[app_settings.REBAC_ZOOKIE_HEADER_NAME] = str(zookie)
        elif transport == "session":
            session = getattr(request, "session", None)
            if session is not None:
                await _session_aset(
                    session,
                    app_settings.REBAC_ZOOKIE_SESSION_KEY,
                    str(zookie),
                )

    @staticmethod
    def _header_meta_key() -> str:
        """Translate the user-visible header name to Django's META key.

        ``X-Rebac-Zookie`` → ``HTTP_X_REBAC_ZOOKIE`` per Django's WSGI
        convention.
        """
        name = app_settings.REBAC_ZOOKIE_HEADER_NAME.upper().replace("-", "_")
        return f"HTTP_{name}"


async def _session_aget(session: Any, key: str) -> Any:
    """Read ``key`` from ``session`` via the async ``SessionBase.aget``.

    Django exposes ``aget`` / ``aset`` on every session backend, so the
    async path never triggers a sync DB call when the session lazily
    loads on first access.
    """
    return await session.aget(key)


async def _session_aset(session: Any, key: str, value: Any) -> None:
    await session.aset(key, value)


def _safe_parse_zookie(raw: str) -> Zookie | None:
    """Parse a Zookie wire string, swallowing malformed input.

    Returns ``None`` on parse failure so a broken / spoofed client
    header doesn't crash request handling. The lost freshness is the
    correct fail-safe: the read falls back to the backend's default
    consistency, which is no worse than no-Zookie behaviour.
    """
    try:
        return Zookie.parse(raw)
    except ValueError:
        return None
    except TypeError:
        return None
