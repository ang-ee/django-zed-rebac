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
        # Candidate folder 2 authorizes API user. Empty-id model create cannot.
        accepted = client.post(f"/{mode}/", {"folder": 2}, format="json")
        assert accepted.status_code == 201, accepted.data
        refused = client.post(f"/{mode}/", {"folder": 1}, format="json")
        assert refused.status_code == 403, refused.data
        assert Doc.objects.with_actor(api).count() == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("INT.drf-filter-backend", "AUDIT.superuser-request")
def test_authenticated_session_keeps_its_own_superuser_carveout():
    with security_world(ZED), override_settings(**HTTP_SETTINGS):
        session, _, _ = identities()
        client = APIClient()
        client.force_login(session)
        response = client.get("/session/")
        assert response.status_code == 200
        assert {row["id"] for row in response.data["rows"]} == {1, 2}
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
