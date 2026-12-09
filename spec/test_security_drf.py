"""DRF authentication owns every check and save, independent of session auth."""

from base64 import b64encode
from contextlib import contextmanager
from functools import partial
from types import ModuleType

import pytest
from django.contrib.auth import get_user_model
from django.core.management.color import no_style
from django.db import connections, router
from django.test import AsyncClient, override_settings
from django.urls import path
from django.utils.deprecation import MiddlewareMixin
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from rebac import (
    ObjectRef,
    RelationshipTuple,
    SubjectRef,
    actor_context,
    anonymous_actor,
    current_actor,
    is_sudo,
    system_context,
    to_subject_ref,
    write_relationships,
)
from rebac.models import PermissionAuditEvent
from spec.app.models import Doc, Folder
from spec.databases import close_worker_connections
from spec.security import security_world
from spec.security_views import PlainAPI

ZED = """
definition auth/user {}
definition auth/anonymous {}
definition spec/folder {
    relation owner: auth/user
    permission read = owner
    permission write = owner
}
definition spec/doc {
    relation viewer: auth/user
    relation folder: spec/folder // rebac:field=folder
    permission read = viewer
    permission write = viewer
    permission delete = viewer
    permission create = folder->write
}
"""
HTTP_SETTINGS = dict(
    ROOT_URLCONF="spec.security_views",
    ALLOWED_HOSTS=["testserver"],
    AUTHENTICATION_BACKENDS=["django.contrib.auth.backends.ModelBackend"],
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    MIDDLEWARE=[
        "django.contrib.sessions.middleware.SessionMiddleware",
        "django.contrib.auth.middleware.AuthenticationMiddleware",
        "rebac.middleware.ActorMiddleware",
    ],
)


def identities():
    User = get_user_model()
    session = User.objects.create_user(username="session", password="secret", is_superuser=True)
    api = User.objects.create_user(username="api", password="secret")
    token = Token.objects.create(user=api)
    with system_context(reason="security fixture"):
        for id_ in (1, 2):
            Folder.objects.create(pk=id_)
            Doc.objects.create(pk=id_, folder_id=id_)
    # The tuples below name these identities, so the rows carry them explicitly;
    # an earlier transactional test may have left the generated sequence moved.
    # Advance each sequence past them, as loaddata does, for later generated rows.
    connection = connections[router.db_for_write(Doc)]
    with connection.cursor() as cursor:
        for statement in connection.ops.sequence_reset_sql(no_style(), [Folder, Doc]):
            cursor.execute(statement)
    write_relationships(
        [
            RelationshipTuple(ObjectRef(type_, str(id_)), relation, to_subject_ref(user))
            for id_, user in ((1, session), (2, api))
            for type_, relation in (("spec/doc", "viewer"), ("spec/folder", "owner"))
        ]
    )
    return session, api, token


def credentials(client, mode, token):
    auth = f"Token {token.key}" if mode == "token" else "Basic " + b64encode(b"api:secret").decode()
    client.credentials(HTTP_AUTHORIZATION=auth)


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("INT.drf-no-actor", "INT.drf-filter-backend", "INT.drf-object-permission")
@pytest.mark.parametrize("mode", ["token", "basic"])
@pytest.mark.parametrize(
    "session_cookie,api_credentials", [(True, False), (False, True), (True, True)]
)
def test_drf_authenticated_identity(mode, session_cookie, api_credentials):
    with security_world(ZED), override_settings(**HTTP_SETTINGS):
        session, api, token = identities()
        client = APIClient()
        if session_cookie:
            client.force_login(session)
        if api_credentials:
            credentials(client, mode, token)
        response = client.get(f"/{mode}/")
        assert response.status_code == 200
        assert response.data["actor"] == (
            str(to_subject_ref(api)) if api_credentials else "auth/anonymous:*"
        )
        assert [row["id"] for row in response.data["rows"]] == ([2] if api_credentials else [])
        assert client.get(f"/{mode}/1/").status_code == 404
        assert client.get(f"/{mode}/2/").status_code == (200 if api_credentials else 404)
        assert current_actor() is None
        assert not is_sudo()


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("INT.drf-create")
@pytest.mark.parametrize("mode", ["token", "basic"])
def test_create_defers_to_candidate_save_gate(mode):
    with security_world(ZED), override_settings(**HTTP_SETTINGS):
        session, api, token = identities()
        client = APIClient()
        client.force_login(session)
        credentials(client, mode, token)
        # The API user owns only an empty folder, and cannot read any doc.
        with system_context(reason="empty parent fixture"):
            Doc.objects.filter(folder_id=2).delete()
        assert Doc.objects.with_actor(api).count() == 0
        # Candidate folder 2 authorizes API user. Empty-id model create cannot.
        accepted = client.post(f"/{mode}/", {"folder": 2}, format="json")
        assert accepted.status_code == 201, accepted.data
        refused = client.post(f"/{mode}/", {"folder": 1}, format="json")
        assert refused.status_code == 403, refused.data
        assert Doc.objects.with_actor(api).count() == 0


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("INT.drf-filter-backend", "AUDIT.superuser-request")
def test_filter_backend_keeps_explicit_superuser_scoped():
    with security_world(ZED), override_settings(**HTTP_SETTINGS):
        session, _, _ = identities()
        client = APIClient()
        client.force_login(session)
        response = client.get("/session/")
        assert response.status_code == 200
        assert {row["id"] for row in response.data["rows"]} == {1}
        assert not is_sudo()


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("INT.drf-no-actor", "INT.drf-filter-backend")
@pytest.mark.parametrize("path", ["unintegrated", "filter-only", "identity", "plain", "function"])
@pytest.mark.parametrize("authenticated", [False, True])
def test_views_install_identity_only_through_permissions(path, authenticated):
    with security_world(ZED), override_settings(**HTTP_SETTINGS, REBAC_STRICT_MODE=False):
        session, api, token = identities()
        client = APIClient(enforce_csrf_checks=True)
        client.force_login(session)
        if authenticated:
            credentials(client, "token", token)
        response = client.get(f"/{path}/")
        assert response.status_code == 200
        data = response.json()
        installed = authenticated and path not in {"unintegrated", "filter-only"}
        assert data["actor"] == (str(to_subject_ref(api)) if installed else "auth/anonymous:*")
        assert [r["id"] for r in data["rows"]] == ([2] if installed else [])
        if path == "plain":
            assert data["render_actor"] == data["actor"]
        assert client.delete("/unintegrated/1/").status_code == 404
        assert current_actor() is None
        assert not is_sudo()


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("INT.drf-no-actor", "AUDIT.superuser-request")
@pytest.mark.parametrize("superuser", [False, True])
def test_configured_resolver_preserves_delegated_identity(superuser):
    zed = ZED.replace(
        "definition auth/user {}", "definition auth/user {}\ndefinition auth/apikey {}"
    )
    zed = zed.replace("relation viewer: auth/user", "relation viewer: auth/user | auth/apikey")
    with (
        security_world(zed),
        override_settings(
            **HTTP_SETTINGS, REBAC_ACTOR_RESOLVER="spec.security_views.delegated_resolver"
        ),
    ):
        session, api, token = identities()
        api.is_superuser = superuser
        api.save()
        with system_context(reason="delegated fixture"):
            Doc.objects.create(pk=3, folder_id=2)
        actor = SubjectRef.of("auth/apikey", "limited")
        write_relationships([RelationshipTuple(ObjectRef("spec/doc", "3"), "viewer", actor)])
        client = APIClient()
        client.force_login(session)
        credentials(client, "token", token)
        for path in ("token", "identity", "plain", "function"):
            response = client.get(f"/{path}/")
            assert response.status_code == 200
            assert response.json()["actor"] == str(actor)
            assert [r["id"] for r in response.json()["rows"]] == [3]
        assert not is_sudo()


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("INT.drf-create", "INT.drf-method-map")
def test_plain_post_without_model_save_has_no_create_gate():
    with security_world(ZED), override_settings(**HTTP_SETTINGS):
        assert APIClient().post("/plain/", {}, format="json").status_code == 201


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("INT.drf-no-actor")
def test_authentication_reuses_middleware_boundary(monkeypatch):
    from rebac.middleware import ActorMiddleware

    initialized = []
    original = ActorMiddleware.__init__

    def initialize(self, get_response):
        initialized.append(None)
        original(self, get_response)

    with security_world(ZED), override_settings(**HTTP_SETTINGS):
        monkeypatch.setattr(ActorMiddleware, "__init__", initialize)
        client = APIClient()
        for _ in range(3):
            assert client.get("/token/").status_code == 200
        assert len(initialized) == 1


@contextmanager
def routed(callback, **settings):
    urls = ModuleType("security_lifetime_urls")
    urls.urlpatterns = [path("probe/", callback)]
    urls.handler500 = handler500
    with override_settings(**{**HTTP_SETTINGS, "ROOT_URLCONF": urls, **settings}):
        yield


def request_get(client, asgi, route, **kwargs):
    if not asgi:
        return client.get(route, **kwargs)
    from threading import current_thread, main_thread

    from asgiref.sync import async_to_sync
    from django.db import connections
    from django.db.backends.signals import connection_created

    # Django runs ASGI handler500 in a non-thread-sensitive worker. Retain its
    # wrappers until the short-lived async client's executor has stopped, then
    # close their current handles on every vendor.
    opened = []
    sender = type(connections["default"])

    def remember(sender, connection, **kwargs):
        if current_thread() is not main_thread() and connection not in opened:
            opened.append(connection)

    connection_created.connect(remember, sender=sender)
    try:
        return async_to_sync(client.get)(route, **kwargs)
    finally:
        connection_created.disconnect(remember, sender=sender)
        close_worker_connections(opened)


def handler500(request):
    from django.http import JsonResponse

    return JsonResponse(
        {"actor": str(current_actor()), "rows": list(Doc.objects.values("id"))}, status=500
    )


# Native middleware extension points: observe lazy data before DRF renders, and
# the response/exception paths after Django has finished calling the view.
class ObserveIdentity(MiddlewareMixin):
    def process_view(self, request, view_func, view_args, view_kwargs):
        request.before_permission = str(current_actor())

    def process_template_response(self, request, response):
        if isinstance(response.data, dict):
            response.data["template_actor"] = str(current_actor())
            if "rows" in response.data:
                response.data["rows"] = list(response.data["rows"])
        return response

    def process_response(self, request, response):
        response["X-Spec-Actor"] = str(current_actor())
        response["X-Spec-Sudo"] = str(is_sudo())
        response["X-Spec-Before"] = getattr(request, "before_permission", "unresolved")
        return response


OBSERVING = [*HTTP_SETTINGS["MIDDLEWARE"], "spec.test_security_drf.ObserveIdentity"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("INT.drf-no-actor", "AUDIT.superuser-request")
@pytest.mark.parametrize("asgi", [False, True])
@pytest.mark.parametrize(
    "resolver", ["rebac.actors.default_resolver", "spec.security_views.async_resolver"]
)
def test_identity_survives_native_request_lifetime(asgi, resolver):

    with (
        security_world(ZED),
        routed(PlainAPI.as_view(), MIDDLEWARE=OBSERVING, REBAC_ACTOR_RESOLVER=resolver),
    ):
        session, api, token = identities()
        login = APIClient()
        login.force_login(session)
        client = AsyncClient() if asgi else APIClient()
        client.cookies = login.cookies
        get = partial(request_get, client, asgi)
        outside = SubjectRef.of("auth/user", "outside")
        with actor_context(outside):
            response = get("/probe/", headers={"authorization": f"Token {token.key}"})
            assert response.status_code == 200
            data = response.json()
            expected = str(to_subject_ref(api))
            assert data["actor"] == data["render_actor"] == data["template_actor"] == expected
            assert data["rows"] == [{"id": 2}]
            assert response["X-Spec-Actor"] == expected
            assert response["X-Spec-Before"] == str(anonymous_actor())
            assert response["X-Spec-Sudo"] == "False"
            assert current_actor() == outside
            assert not is_sudo()


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("INT.drf-no-actor")
@pytest.mark.parametrize("failure", ["handler", "renderer"])
@pytest.mark.parametrize("asgi", [False, True])
def test_exception_handler_and_middleware_keep_drf_actor(failure, asgi):
    from rest_framework.response import Response

    class Broken(PlainAPI):
        def get(self, request):
            if failure == "handler":
                raise RuntimeError("body failed")
            return Response({"raise": True})

    with security_world(ZED), routed(Broken.as_view(), MIDDLEWARE=OBSERVING, DEBUG=False):
        _, api, token = identities()
        client = AsyncClient(raise_request_exception=False) if asgi else APIClient()
        client.raise_request_exception = False
        get = partial(request_get, client, asgi)
        outside = SubjectRef.of("auth/user", "outside")
        with actor_context(outside):
            response = get("/probe/", headers={"authorization": f"Token {token.key}"})
            assert response.status_code == 500
            assert response.json() == {"actor": str(to_subject_ref(api)), "rows": [{"id": 2}]}
            assert response["X-Spec-Actor"] == str(to_subject_ref(api))
            assert current_actor() == outside
            assert not is_sudo()


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("INT.drf-no-actor", "AUDIT.superuser-request")
@pytest.mark.parametrize("route", ["token", "unintegrated", "plain", "function"])
@pytest.mark.parametrize("authenticated", [False, True])
@override_settings(REBAC_AUDIT_BYPASSES=True)
def test_session_superuser_never_enters_drf_sudo(route, authenticated):
    with security_world(ZED), override_settings(**HTTP_SETTINGS):
        session, _, token = identities()
        client = APIClient()
        client.force_login(session)
        if authenticated:
            credentials(client, "token", token)
        before = PermissionAuditEvent.objects.filter(kind="sudo.bypass").count()
        assert client.get(f"/{route}/").status_code == 200
        assert PermissionAuditEvent.objects.filter(kind="sudo.bypass").count() == before
        assert not is_sudo()


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("INT.drf-no-actor")
def test_native_overrides_and_pre_dispatch_reads_are_anonymous():
    from django.db import transaction
    from django.utils.decorators import method_decorator
    from django.views.decorators.csrf import csrf_exempt

    @method_decorator(csrf_exempt, name="dispatch")
    class Overrides(PlainAPI):
        @classmethod
        def as_view(cls, **kwargs):
            return transaction.atomic(super().as_view(**kwargs))

        def dispatch(self, request, *args, **kwargs):
            assert current_actor() == anonymous_actor()
            assert not is_sudo()
            assert list(Doc.objects.values_list("pk", flat=True)) == []
            return super().dispatch(request, *args, **kwargs)

        def initial(self, request, *args, **kwargs):
            assert current_actor() == anonymous_actor()
            return super().initial(request, *args, **kwargs)

        def perform_authentication(self, request):
            # DRF's documented lazy authentication: request.user resolves later.
            assert current_actor() == anonymous_actor()

    with security_world(ZED), routed(Overrides.as_view(), REBAC_STRICT_MODE=False):
        session, api, token = identities()
        client = APIClient()
        client.force_login(session)
        credentials(client, "token", token)
        response = client.get("/probe/")
        assert response.status_code == 200
        assert response.json()["actor"] == str(to_subject_ref(api))
        assert response.json()["rows"] == [{"id": 2}]
        assert current_actor() is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("INT.drf-no-actor")
def test_authentication_itself_is_anonymous_even_in_non_strict_mode():
    from rest_framework.authentication import BaseAuthentication

    class ProbeAuthentication(BaseAuthentication):
        def authenticate(self, request):
            assert current_actor() == anonymous_actor()
            assert list(Doc.objects.values_list("pk", flat=True)) == []
            return None

    class ProbeAPI(PlainAPI):
        authentication_classes = (ProbeAuthentication,)

    with (
        security_world(ZED),
        routed(
            ProbeAPI.as_view(),
            REBAC_STRICT_MODE=False,
            REBAC_ACTOR_RESOLVER="spec.security_views.declining_resolver",
        ),
    ):
        identities()
        with actor_context(SubjectRef.of("auth/user", "outside")):
            response = APIClient().get("/probe/")
            assert response.json()["actor"] == str(anonymous_actor())
            assert current_actor() == SubjectRef.of("auth/user", "outside")


@pytest.mark.contract("INT.drf-no-actor", "SCHEMA.checks-silenced")
def test_missing_permission_is_a_url_warning_including_initkwargs_and_defaults():
    from django.core.checks import Warning, run_checks
    from django.urls import include
    from rest_framework.permissions import AllowAny
    from rest_framework.settings import api_settings

    from rebac.drf import RebacIdentity, RebacPermission
    from spec.security_views import Unintegrated, function_view

    urls = ModuleType("identity_warning_urls")
    with override_settings(
        REST_FRAMEWORK={"DEFAULT_PERMISSION_CLASSES": ["rebac.drf.RebacIdentity"]}
    ):

        class Defaults(PlainAPI):
            permission_classes = api_settings.DEFAULT_PERMISSION_CLASSES

        urls.urlpatterns = [
            path("missing/", Unintegrated.as_view({"get": "list"})),
            path(
                "nested/",
                include(
                    [
                        path("overridden/", PlainAPI.as_view(permission_classes=[AllowAny])),
                    ]
                ),
            ),
            path("identity/", PlainAPI.as_view(permission_classes=[RebacIdentity])),
            path("permission/", PlainAPI.as_view(permission_classes=[RebacPermission])),
            path("default/", Defaults.as_view()),
            path("function/", function_view),
        ]
        with override_settings(ROOT_URLCONF=urls):
            issues = run_checks(tags=["urls"])
            warnings = [issue for issue in issues if issue.id == "rebac.W018"]
            assert len(warnings) == 2
            assert all(isinstance(issue, Warning) for issue in warnings)
            assert any("missing/" in issue.msg for issue in warnings)
            assert any("nested/overridden/" in issue.msg for issue in warnings)
            assert not any(issue.id == "rebac.E029" for issue in issues)
            with override_settings(REBAC_ENABLED=False):
                assert not any(issue.id == "rebac.W018" for issue in run_checks(tags=["urls"]))


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("INT.drf-no-actor")
@pytest.mark.parametrize("cache_mode", ["page", "site"])
@pytest.mark.parametrize("enabled", [True, False])
def test_native_drf_response_caches(cache_mode, enabled):
    from django.core.cache import cache
    from django.utils.decorators import method_decorator
    from django.views.decorators.cache import cache_page
    from django.views.decorators.vary import vary_on_headers

    class Cacheable(PlainAPI):
        @method_decorator(vary_on_headers("Authorization"))
        def get(self, request):
            return super().get(request)

    if cache_mode == "page":
        Cacheable = method_decorator(cache_page(60), name="get")(Cacheable)
    middleware = HTTP_SETTINGS["MIDDLEWARE"]
    if cache_mode == "site":
        middleware = [
            "django.middleware.cache.UpdateCacheMiddleware",
            *middleware,
            "django.middleware.cache.FetchFromCacheMiddleware",
        ]
    with (
        security_world(ZED),
        routed(
            Cacheable.as_view(),
            MIDDLEWARE=middleware,
            CACHES={
                "default": {
                    "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                    "LOCATION": f"security-{cache_mode}-{enabled}",
                }
            },
            REBAC_ENABLED=enabled,
        ),
    ):
        _, api, token = identities()
        client = APIClient()
        credentials(client, "token", token)
        cache.clear()
        try:
            first = client.get("/probe/")
            second = client.get("/probe/")
            assert first.status_code == second.status_code == 200
            assert first.content == second.content
            assert first.json()["rows"] == ([{"id": 2}] if enabled else [{"id": 1}, {"id": 2}])
            assert first.json()["actor"] == str(to_subject_ref(api))
            assert APIClient().get("/probe/").json()["rows"] == (
                [] if enabled else [{"id": 1}, {"id": 2}]
            )
            assert current_actor() is None
        finally:
            cache.clear()


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("INT.drf-no-actor")
@pytest.mark.parametrize("response_type", ["file", "stream"])
def test_native_streaming_responses_keep_explicit_iterator_actor(response_type):
    from io import BytesIO

    from django.http import FileResponse, StreamingHttpResponse

    class Streaming(PlainAPI):
        def get(self, request):
            rows = Doc.objects.with_actor(current_actor()).values_list("id", flat=True).iterator()
            if response_type == "file":
                return FileResponse(BytesIO(",".join(str(pk) for pk in rows).encode()))
            return StreamingHttpResponse(str(pk) for pk in rows)

    with security_world(ZED), routed(Streaming.as_view()):
        session, _, token = identities()
        client = APIClient()
        client.force_login(session)
        credentials(client, "token", token)
        response = client.get("/probe/")
        assert response.status_code == 200
        assert response.streaming
        assert current_actor() is None
        assert b"".join(response.streaming_content) == b"2"
        assert current_actor() is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("INT.drf-no-actor", "ENF.disabled-other-gates")
def test_disabled_drf_resolves_identity_without_filtering():
    with security_world(ZED), override_settings(**HTTP_SETTINGS, REBAC_ENABLED=False):
        session, api, token = identities()
        client = APIClient()
        client.force_login(session)
        credentials(client, "token", token)
        outside = SubjectRef.of("auth/user", "outside")
        with actor_context(outside):
            for route in ("token", "plain", "unintegrated"):
                response = client.get(f"/{route}/")
                assert response.status_code == 200
                expected = anonymous_actor() if route == "unintegrated" else to_subject_ref(api)
                assert response.json()["actor"] == str(expected)
                assert [r["id"] for r in response.json()["rows"]] == [1, 2]
            assert client.get("/token/1/").status_code == 200
            assert current_actor() == outside
            assert not is_sudo()


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("INT.drf-no-actor", "AUDIT.superuser-request")
@pytest.mark.parametrize("asgi", [False, True])
@override_settings(REBAC_AUDIT_BYPASSES=True)
def test_ordinary_django_view_keeps_own_subject_superuser_behavior(asgi):
    from django.http import JsonResponse

    def view(request):
        return JsonResponse(
            {
                "actor": str(current_actor()),
                "rows": list(Doc.objects.values("id")),
                "sudo": is_sudo(),
            }
        )

    with security_world(ZED), routed(view, MIDDLEWARE=OBSERVING):
        session, _, _ = identities()
        login = APIClient()
        login.force_login(session)
        client = AsyncClient() if asgi else APIClient()
        client.cookies = login.cookies
        get = partial(request_get, client, asgi)
        before = PermissionAuditEvent.objects.filter(kind="sudo.bypass").count()
        response = get("/probe/")
        assert response.json() == {
            "actor": str(to_subject_ref(session)),
            "rows": [{"id": 1}, {"id": 2}],
            "sudo": True,
        }
        assert response["X-Spec-Actor"] == str(to_subject_ref(session))
        assert response["X-Spec-Sudo"] == "True"
        assert PermissionAuditEvent.objects.filter(kind="sudo.bypass").count() == before + 1
        assert current_actor() is None
        assert not is_sudo()
