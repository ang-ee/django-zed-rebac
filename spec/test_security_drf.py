"""DRF authentication owns every check and save, independent of session auth."""

from base64 import b64encode

import pytest
from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from rebac import (
    ObjectRef,
    RelationshipTuple,
    SubjectRef,
    actor_context,
    current_actor,
    is_sudo,
    system_context,
    to_subject_ref,
    write_relationships,
)
from spec.app.models import Doc, Folder
from spec.security import security_world
from spec.security_views import Tokens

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
            Doc.objects.create(folder_id=id_)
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
@pytest.mark.contract("INT.drf-no-actor")
def test_view_scope_restores_actor_when_handler_raises():
    class Broken(Tokens):
        def list(self, request, *args, **kwargs):
            assert current_actor() == to_subject_ref(request.user)
            raise RuntimeError("body failed")

    with security_world(ZED), override_settings(**HTTP_SETTINGS):
        _, api, _ = identities()
        request = APIRequestFactory().get("/")
        force_authenticate(request, user=api)
        ambient = SubjectRef.of("auth/user", "outside")
        with actor_context(ambient):
            with pytest.raises(RuntimeError, match="body failed"):
                Broken.as_view({"get": "list"})(request)
            assert current_actor() == ambient
            assert not is_sudo()


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("INT.drf-no-actor", "INT.drf-filter-backend")
@pytest.mark.parametrize("path", ["unintegrated", "plain", "function"])
@pytest.mark.parametrize("authenticated", [False, True])
def test_views_without_helpers_use_only_drf_identity(path, authenticated):
    with security_world(ZED), override_settings(**HTTP_SETTINGS, REBAC_STRICT_MODE=False):
        session, api, token = identities()
        client = APIClient(enforce_csrf_checks=True)
        client.force_login(session)
        if authenticated:
            credentials(client, "token", token)
        response = client.get(f"/{path}/")
        assert response.status_code == 200
        data = response.json()
        assert data["actor"] == (str(to_subject_ref(api)) if authenticated else "auth/anonymous:*")
        assert [r["id"] for r in data["rows"]] == ([2] if authenticated else [])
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
        for path in ("token", "unintegrated", "plain", "function"):
            response = client.get(f"/{path}/")
            assert response.status_code == 200
            assert response.json()["actor"] == str(actor)
            assert [r["id"] for r in response.json()["rows"]] == [3]
        assert not is_sudo()


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("INT.drf-no-actor")
def test_lazy_render_restores_scope_on_exception():
    from rest_framework.response import Response

    from spec.security_views import PlainAPI

    class BrokenRender(PlainAPI):
        def get(self, request):
            return Response({"raise": True})

    with security_world(ZED):
        _, api, _ = identities()
        request = APIRequestFactory().get("/")
        force_authenticate(request, user=api)
        outside = SubjectRef.of("auth/user", "outside")
        with actor_context(outside):
            response = BrokenRender.as_view()(request)
            assert current_actor() == outside
            with pytest.raises(RuntimeError, match=f"render failed as {to_subject_ref(api)}"):
                response.render()
            assert current_actor() == outside
            assert not is_sudo()


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("INT.drf-create", "INT.drf-method-map")
def test_plain_post_without_model_save_has_no_create_gate():
    with security_world(ZED), override_settings(**HTTP_SETTINGS):
        assert APIClient().post("/plain/", {}, format="json").status_code == 201


@pytest.mark.contract("INT.drf-no-actor", "SCHEMA.checks-silenced")
def test_unsupported_drf_boundaries_are_checked_and_refused():
    from types import ModuleType

    from django.core.checks import run_checks
    from django.core.exceptions import ImproperlyConfigured
    from django.urls import path
    from rest_framework.decorators import api_view
    from rest_framework.views import APIView

    from spec.security_views import PlainAPI

    class AsyncAPI(APIView):
        async def get(self, request):
            raise AssertionError("body must not run")

    class CustomAPI(PlainAPI):
        def perform_authentication(self, request):
            raise AssertionError("body must not run")

    @api_view(["GET"])
    async def async_function(request):
        raise AssertionError("body must not run")

    callbacks = [AsyncAPI.as_view(), CustomAPI.as_view(), async_function]
    urlconf = ModuleType("unsupported_drf_urls")
    urlconf.urlpatterns = [path(str(i), v) for i, v in enumerate(callbacks)]
    with override_settings(ROOT_URLCONF=urlconf):
        errors = [e for e in run_checks(tags=["urls"]) if e.id == "rebac.E029"]
        assert len(errors) == 3
        for callback in callbacks:
            with pytest.raises(ImproperlyConfigured, match=r"rebac\.E029"):
                callback(APIRequestFactory().get("/"))
        assert current_actor() is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("INT.drf-no-actor")
def test_streaming_drf_is_refused():
    from django.core.exceptions import ImproperlyConfigured
    from django.http import StreamingHttpResponse

    from spec.security_views import PlainAPI

    class Streaming(PlainAPI):
        def get(self, request):
            return StreamingHttpResponse(iter(["body"]))

    with pytest.raises(ImproperlyConfigured, match="streaming DRF"):
        Streaming.as_view()(APIRequestFactory().get("/"))


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("INT.drf-no-actor")
def test_authentication_itself_is_anonymous_even_in_non_strict_mode():
    from rest_framework.authentication import BaseAuthentication

    from rebac import anonymous_actor
    from spec.security_views import PlainAPI

    class ProbeAuthentication(BaseAuthentication):
        def authenticate(self, request):
            assert current_actor() == anonymous_actor()
            assert list(Doc.objects.values_list("pk", flat=True)) == []
            return None

    class ProbeAPI(PlainAPI):
        authentication_classes = (ProbeAuthentication,)

    with (
        security_world(ZED),
        override_settings(
            REBAC_STRICT_MODE=False, REBAC_ACTOR_RESOLVER="spec.security_views.declining_resolver"
        ),
    ):
        identities()
        with actor_context(SubjectRef.of("auth/user", "outside")):
            response = ProbeAPI.as_view()(APIRequestFactory().get("/"))
            assert response.data["actor"] == str(anonymous_actor())
            response.render()
            assert current_actor() == SubjectRef.of("auth/user", "outside")


@pytest.mark.contract("INT.drf-no-actor", "SCHEMA.checks-silenced")
def test_async_viewset_actions_are_checked_and_refused():
    from types import ModuleType

    from django.core.checks import run_checks
    from django.core.exceptions import ImproperlyConfigured
    from django.urls import path
    from rest_framework.viewsets import ViewSet

    class AsyncList(ViewSet):
        async def list(self, request):
            raise AssertionError("async body must not run")

    callback = AsyncList.as_view({"get": "list"})
    urls = ModuleType("async_viewset_urls")
    urls.urlpatterns = [path("", callback)]
    with override_settings(ROOT_URLCONF=urls):
        assert any(e.id == "rebac.E029" for e in run_checks(tags=["urls"]))
        with pytest.raises(ImproperlyConfigured, match=r"rebac\.E029"):
            callback(APIRequestFactory().get("/"))
    assert current_actor() is None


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
