"""Enforcement controls permission decisions, never the identity of the reader."""

import asyncio
from contextlib import nullcontext

import pytest
from asgiref.sync import async_to_sync, sync_to_async
from django.contrib.auth import get_user_model
from django.db import connection
from django.db.models import Count, Prefetch, Subquery
from django.http import JsonResponse
from django.test import AsyncClient, RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from rebac import (
    SubjectRef,
    Zookie,
    actor_context,
    anonymous_actor,
    current_actor,
    current_evaluator,
    current_zookie,
    evaluator_scope,
    is_sudo,
    record_zookie,
    sudo,
    to_subject_ref,
    zookie_scope,
)
from rebac.graphql.strawberry import RebacChannelsConsumerMixin
from rebac.middleware import ActorMiddleware
from rebac.models import PermissionAuditEvent
from rebac.relation_loading import relation_actor
from spec.app.models import Doc, Folder
from spec.security import security_world
from spec.security_views import PlainAPI
from spec.test_security_drf import (
    OBSERVING,
    ZED,
    identities,
    request_get,
    routed,
)

READER = SubjectRef.of("auth/user", "reader")
OTHER = SubjectRef.of("auth/user", "other")
READ_ZED = ZED.replace(
    "permission read = viewer", "permission read__label = viewer\n    permission read = viewer"
)


@pytest.mark.django_db
@pytest.mark.contract("ENF.disabled-identity", "ENF.effective-actor-observer")
@override_settings(REBAC_ENABLED=False)
def test_disabled_observers_keep_pinned_then_ambient_reader():
    assert current_actor() is None
    with CaptureQueriesContext(connection) as queries:
        assert Doc.objects.all().effective_actor(strict=True) == (None, True)
        assert relation_actor(Doc.objects.all()) is None
        assert Doc().effective_actor(strict=True) == (None, True)
        pinned = Doc.objects.with_actor(READER)
        row = Doc(pk=1).with_actor(READER)
        carried = Folder(pk=1).with_actor(READER).doc_set.all()
        for scope in (nullcontext(), actor_context(OTHER)):
            with scope:
                for obj in (pinned, row, carried):
                    assert obj.effective_actor(strict=True) == (READER, True)
                assert relation_actor(pinned) == relation_actor(carried) == READER
        with actor_context(OTHER), sudo(reason="observer precedence"):
            assert Doc.objects.all().effective_actor() == (OTHER, True)
            assert Doc().effective_actor() == (OTHER, True)
            assert relation_actor(Doc.objects.all()) == OTHER
            assert pinned.effective_actor() == (READER, True)
            assert relation_actor(pinned) == READER
            assert row.effective_actor() == (READER, True)
            assert Doc.objects.sudo(reason="explicit bypass").effective_actor() == (OTHER, True)
        assert not queries


def read_rows(queryset):
    return [(row.pk, row.label) for row in queryset]


async def read_async_rows(queryset):
    return [(row.pk, row.label) async for row in queryset.aiterator(chunk_size=1)]


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract(
    "ENF.disabled-querysets",
    "ENF.disabled-relation-loading",
    "ENF.disabled-stamps",
    "ENF.disabled-identity",
    "COST.disabled-no-statement",
)
@override_settings(REBAC_ENABLED=False, REBAC_AUDIT_BYPASSES=True)
def test_disabled_read_surfaces_keep_rows_and_statement_counts_with_identity():
    assert current_actor() is None
    with security_world(READ_ZED):
        folder = Folder.objects.create(pk=1)
        Doc.objects.create(pk=1, folder=folder, label="alpha")
        Doc.objects.create(pk=2, folder=folder, label="beta")
        expected = [(1, "alpha"), (2, "beta")]
        observations = [
            (read_rows, expected),
            (lambda q: read_rows(q.iterator(chunk_size=1)), expected),
            (async_to_sync(read_async_rows), expected),
            (lambda q: list(q.values_list("pk", "label")), expected),
            (
                lambda q: list(q.values("pk", "label")),
                [{"pk": 1, "label": "alpha"}, {"pk": 2, "label": "beta"}],
            ),
            (lambda q: (q.get(pk=2).pk, q.get(pk=2).label), (2, "beta")),
            (lambda q: q.count(), 2),
            (lambda q: q.exists(), True),
            (lambda q: q.aggregate(total=Count("pk")), {"total": 2}),
            (lambda q: read_rows(q.scoped()), expected),
            (lambda q: q.scoped_for_aggregate().count(), 2),
            (
                lambda q: list(
                    q.annotate(visible=q.readable("label")).values_list("pk", "visible")
                ),
                expected,
            ),
            (lambda q: read_rows(q.filter(pk__in=Subquery(q.values("pk")))), expected),
            (lambda q: read_rows(q.order_by().union(q.order_by()).order_by("pk")), expected),
            (
                lambda q: [(row.pk, row.folder.pk) for row in q.rebac_select_related("folder")],
                [(1, 1), (2, 1)],
            ),
            (
                lambda q: list(q.rebac_select_related("folder").values_list("pk", "folder__pk")),
                [(1, 1), (2, 1)],
            ),
            (
                lambda q: [(row.pk, row.folder.pk) for row in q.rebac_prefetch_related("folder")],
                [(1, 1), (2, 1)],
            ),
            (
                lambda q: [
                    (row.pk, row.folder.pk)
                    for row in q.prefetch_related(
                        Prefetch("folder", queryset=Folder.objects.with_actor(OTHER))
                    )
                ],
                [(1, 1), (2, 1)],
            ),
        ]
        before = PermissionAuditEvent.objects.filter(kind="sudo.bypass").count()
        for mode in ("allow", "redact", "omit", "raise"):
            with (
                pytest.warns(RuntimeWarning, match="rebac.W008")
                if mode == "raise"
                else nullcontext()
            ):
                base = Doc.objects.order_by("pk").on_field_deny(mode)
                for observe, wanted in observations:
                    with CaptureQueriesContext(connection) as bare_queries:
                        bare = observe(base.all())
                    for pinned in (False, True):
                        with nullcontext() if pinned else actor_context(READER):
                            query = base.all()
                            if pinned:
                                query = query.with_actor(READER)
                            with CaptureQueriesContext(connection) as actor_queries:
                                answer = observe(query)
                        assert answer == bare == wanted
                        assert len(actor_queries) == len(bare_queries)
        # Related-manager pins also survive a plain reverse prefetch, including cached reads.
        for reader in (None, READER):
            query = Folder.objects.all() if reader is None else Folder.objects.with_actor(reader)
            with CaptureQueriesContext(connection) as queries:
                rows = list(query.prefetch_related("doc_set"))
                children = list(rows[0].doc_set.all())
            assert len(queries) == 2
            assert [row.pk for row in children] == [1, 2]
            assert all(row.actor() == reader for row in [*rows, *children])
        assert PermissionAuditEvent.objects.filter(kind="sudo.bypass").count() == before


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract(
    "ENF.disabled-stamps", "ENF.disabled-identity", "ENF.disabled-relation-loading"
)
@pytest.mark.parametrize("asynchronous", [False, True])
@override_settings(REBAC_ENABLED=False)
def test_disabled_iterators_keep_call_time_reader_on_root_and_joined_rows(asynchronous):
    with security_world(READ_ZED):
        folder = Folder.objects.create(pk=1)
        for pk in (1, 2):
            Doc.objects.create(pk=pk, folder=folder, label=str(pk))
        with actor_context(READER):
            query = Doc.objects.rebac_select_related("folder").order_by("pk")
            stream = query.aiterator(chunk_size=1) if asynchronous else query.iterator(chunk_size=1)

        async def collect():
            return [row async for row in stream]

        with actor_context(OTHER):
            rows = async_to_sync(collect)() if asynchronous else list(stream)
            assert [row.pk for row in rows] == [1, 2]
            assert all(row.actor() == row.folder.actor() == READER for row in rows)
            assert all(row.effective_actor() == (READER, True) for row in rows)
            assert all(row.folder.effective_actor() == (READER, True) for row in rows)


def http_identity(request):
    return JsonResponse(
        {
            "actor": str(current_actor()),
            "sudo": is_sudo(),
            "rows": list(Doc.objects.order_by("pk").values_list("pk", flat=True)),
        }
    )


async def async_http_identity(request):
    return await sync_to_async(http_identity)(request)


async def channel_identity(user):
    class Consumer:
        async def connect(self):
            self.identity = current_actor()
            self.resolved = Doc.objects.all().effective_actor()

        async def disconnect(self, code):
            assert current_actor() == self.identity

    class Connection(RebacChannelsConsumerMixin, Consumer):
        pass

    connection = Connection()
    connection.scope = {"user": user}
    outside = current_actor()
    await connection.connect()
    try:
        return connection.identity, connection.resolved
    finally:
        await connection.disconnect(1000)
        assert current_actor() == outside


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract(
    "ENF.disabled-identity", "INT.gql-channels-actor", "AUDIT.disabled-no-bypass-rows"
)
@pytest.mark.parametrize("asgi", [False, True])
@pytest.mark.parametrize("async_view", [False, True])
@pytest.mark.parametrize("superuser", [False, True])
@override_settings(REBAC_ENABLED=False, REBAC_AUDIT_BYPASSES=True)
def test_disabled_http_and_channels_agree_on_requester(asgi, async_view, superuser):
    view = async_http_identity if async_view else http_identity
    with security_world(ZED), routed(view):
        session, api, _ = identities()
        user = session if superuser else api
        login = APIClient()
        login.force_login(user)
        client = AsyncClient() if asgi else APIClient()
        client.cookies = login.cookies
        with actor_context(OTHER), sudo(reason="outer caller"):
            before = PermissionAuditEvent.objects.filter(kind="sudo.bypass").count()
            response = request_get(client, asgi, "/probe/")
            assert response.status_code == 200
            assert response.json() == {
                "actor": str(to_subject_ref(user)),
                "sudo": False,
                "rows": [1, 2],
            }
            identity, resolved = async_to_sync(channel_identity)(user)
            assert str(identity) == response.json()["actor"]
            assert resolved == (identity, True)
            assert current_actor() == OTHER
            assert is_sudo()
            assert PermissionAuditEvent.objects.filter(kind="sudo.bypass").count() == before


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("ENF.disabled-identity", "INT.drf-no-actor", "ENF.request-entry-anonymous")
@pytest.mark.parametrize("asgi", [False, True])
@pytest.mark.parametrize(
    "resolver",
    [
        "rebac.actors.default_resolver",
        "spec.security_views.async_resolver",
        "spec.security_views.delegated_resolver",
        "spec.security_views.declining_resolver",
    ],
)
@override_settings(REBAC_ENABLED=False)
def test_disabled_drf_installs_identity_only_after_authentication(asgi, resolver):
    with (
        security_world(ZED),
        routed(PlainAPI.as_view(), MIDDLEWARE=OBSERVING, REBAC_ACTOR_RESOLVER=resolver),
    ):
        session, api, token = identities()
        login = APIClient()
        login.force_login(session)
        client = AsyncClient() if asgi else APIClient()
        client.cookies = login.cookies
        expected = str(to_subject_ref(api))
        if resolver.endswith("delegated_resolver"):
            expected = "auth/apikey:limited"
        elif resolver.endswith("declining_resolver"):
            expected = str(anonymous_actor())
        with actor_context(OTHER):
            response = request_get(
                client, asgi, "/probe/", headers={"authorization": f"Token {token.key}"}
            )
            assert response.status_code == 200
            data = response.json()
            assert data["actor"] == data["render_actor"] == data["template_actor"] == expected
            assert data["rows"] == [{"id": 1}, {"id": 2}]
            assert response["X-Spec-Before"] == str(anonymous_actor())
            assert response["X-Spec-Actor"] == expected
            assert response["X-Spec-Sudo"] == "False"
            assert current_actor() == OTHER


@pytest.mark.contract(
    "ENF.disabled-identity", "ENF.middleware-scopes", "ENF.request-entry-anonymous"
)
@pytest.mark.parametrize(
    ("asynchronous", "outcome"),
    [(False, "return"), (False, "error"), (True, "return"), (True, "error"), (True, "cancel")],
)
@pytest.mark.parametrize("transport", ["header", "session"])
@override_settings(REBAC_ENABLED=False, REBAC_AUDIT_ENABLED=False)
def test_disabled_middleware_resets_scopes_without_zookie_transport(
    asynchronous, outcome, transport
):
    class UnreadSession:
        def get(self, key):
            raise AssertionError("unenforced request read Zookie session state")

        async def aget(self, key):
            return self.get(key)

        def __setitem__(self, key, value):
            raise AssertionError("unenforced request wrote Zookie session state")

        async def aset(self, key, value):
            self[key] = value

    request = RequestFactory().get("/", HTTP_X_REBAC_ZOOKIE=str(Zookie("local", "2")))
    request.user = get_user_model()(pk=42, username="reader")
    request.session = UnreadSession()
    seen = []

    def view(request):
        assert current_actor() == to_subject_ref(request.user)
        assert not is_sudo()
        assert current_evaluator() is not None
        assert current_evaluator() is not outer_evaluator
        assert all(current_evaluator() is not earlier for earlier in seen)
        seen.append(current_evaluator())
        assert current_zookie() is None
        record_zookie(Zookie("local", "3"))
        if outcome == "error":
            raise RuntimeError("view failed")
        if outcome == "cancel":
            raise asyncio.CancelledError
        return JsonResponse({"ok": True})

    def response(request):
        assert current_actor() == anonymous_actor()
        assert not is_sudo()
        middleware.process_view(request, view, (), {})
        return view(request)

    async def async_response(request):
        assert current_actor() == anonymous_actor()
        assert not is_sudo()
        await sync_to_async(middleware.process_view)(request, view, (), {})
        return view(request)

    middleware = ActorMiddleware(async_response if asynchronous else response)
    parent_zookie = Zookie("local", "1")
    with (
        override_settings(REBAC_ZOOKIE_TRANSPORT=transport),
        actor_context(OTHER),
        sudo(reason="outer request"),
        evaluator_scope() as outer_evaluator,
        zookie_scope(initial=parent_zookie),
    ):
        for _ in range(2):
            error = RuntimeError if outcome == "error" else asyncio.CancelledError
            with pytest.raises(error) if outcome != "return" else nullcontext():
                result = async_to_sync(middleware)(request) if asynchronous else middleware(request)
                assert "X-Rebac-Zookie" not in result
            assert current_actor() == OTHER
            assert is_sudo()
            assert current_evaluator() is outer_evaluator
            assert current_zookie() == parent_zookie
