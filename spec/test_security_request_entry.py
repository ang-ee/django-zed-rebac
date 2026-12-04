"""The unresolved request has anonymous authority, including opaque callbacks."""

from functools import partial, wraps
from types import ModuleType

import pytest
from django.core.checks import run_checks
from django.http import JsonResponse
from django.test import AsyncClient, override_settings
from django.urls import path
from django.utils.deprecation import MiddlewareMixin
from rest_framework.permissions import AllowAny, BasePermission
from rest_framework.routers import APIRootView
from rest_framework.test import APIClient
from rest_framework.urlpatterns import format_suffix_patterns

from rebac import SubjectRef, actor_context, anonymous_actor, current_actor, is_sudo, sudo
from rebac.drf import RebacIdentity
from rebac.models import PermissionAuditEvent
from spec.app.models import Doc
from spec.security import security_world
from spec.security_views import PlainAPI
from spec.test_security_drf import HTTP_SETTINGS, ZED, identities, request_get, routed


def snapshot():
    return {
        "actor": str(current_actor()),
        "sudo": is_sudo(),
        "rows": list(Doc.objects.values("id")),
    }


def missing(request, exception):
    return JsonResponse(snapshot(), status=404)


def broken(request):
    return JsonResponse(snapshot(), status=500)


class BeforeView(MiddlewareMixin):
    def process_request(self, request):
        request.entry = snapshot()
        if request.path == "/early/":
            return JsonResponse(request.entry)
        if request.path == "/broken/":
            raise RuntimeError("failure before URL resolution")

    def process_response(self, request, response):
        response["X-Entry-Actor"] = request.entry["actor"]
        response["X-Entry-Sudo"] = str(request.entry["sudo"])
        return response


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract(
    "ENF.middleware-actor",
    "ENF.middleware-anonymous",
    "AUDIT.superuser-request",
    "ENF.request-entry-anonymous",
)
@pytest.mark.parametrize("strict", [True, False])
@pytest.mark.parametrize("asgi", [False, True])
@pytest.mark.parametrize(("route", "status"), [("early", 200), ("missing", 404), ("broken", 500)])
def test_request_entry_and_unresolved_error_handlers_are_anonymous(strict, asgi, route, status):
    urls = ModuleType("anonymous_entry_urls")
    urls.urlpatterns = [path("unused/", PlainAPI.as_view())]
    urls.handler404 = missing
    urls.handler500 = broken
    with (
        security_world(ZED),
        override_settings(
            **{
                **HTTP_SETTINGS,
                "ROOT_URLCONF": urls,
                "MIDDLEWARE": [
                    *HTTP_SETTINGS["MIDDLEWARE"],
                    "spec.test_security_request_entry.BeforeView",
                ],
                "REBAC_STRICT_MODE": strict,
                "DEBUG": False,
            }
        ),
    ):
        session, _, _ = identities()
        login = APIClient()
        login.force_login(session)
        client = AsyncClient() if asgi else APIClient()
        client.raise_request_exception = False
        client.cookies = login.cookies
        outside = SubjectRef.of("auth/user", "outside")
        with actor_context(outside), sudo(reason="outside the HTTP request"):
            before = PermissionAuditEvent.objects.filter(kind="sudo.bypass").count()
            response = request_get(client, asgi, f"/{route}/")
            assert response.status_code == status
            assert response.json() == {"actor": str(anonymous_actor()), "sudo": False, "rows": []}
            if route != "broken":
                # Django skips this middleware's response hook when its own
                # process_request raises. handler500's body checks that path.
                assert response["X-Entry-Actor"] == str(anonymous_actor())
                assert response["X-Entry-Sudo"] == "False"
            assert PermissionAuditEvent.objects.filter(kind="sudo.bypass").count() == before
            assert current_actor() == outside
            assert is_sudo()
        assert current_actor() is None
        assert not is_sudo()


def wrap_callback(callback, shape):
    def closure(request, *args, **kwargs):
        return callback(request, *args, **kwargs)

    class CallableView:
        def __call__(self, request, *args, **kwargs):
            return callback(request, *args, **kwargs)

    if shape == "view-type":
        view_type = callback.cls

        def from_class(request):
            return view_type.as_view()(request)

        return from_class
    if shape == "module":
        views = ModuleType("forwarded_views")
        views.callback = callback

        def from_module(request):
            return views.callback(request)

        return from_module
    if shape == "closure":
        return closure
    if shape == "callable":
        return CallableView()
    if shape == "partial":
        return partial(callback)
    if shape == "wrapped-chain":
        # __wrapped__ alone, without copied cls/view_class attributes.
        closure.__wrapped__ = wraps(callback)(lambda *args, **kwargs: callback(*args, **kwargs))
        return closure
    if shape in {"view-class", "null-cls", "conflicting-cls"}:
        from django.views import View

        closure.view_class = callback.cls
        if shape != "view-class":
            closure.cls = None if shape == "null-cls" else View
        return closure
    raise AssertionError(shape)


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract(
    "INT.drf-no-actor", "AUDIT.superuser-request", "ENF.middleware-actor", "INT.drf-wrapped-view"
)
@pytest.mark.parametrize(
    "shape",
    [
        "closure",
        "callable",
        "partial",
        "wrapped-chain",
        "view-class",
        "view-type",
        "module",
        "null-cls",
        "conflicting-cls",
    ],
)
@pytest.mark.parametrize("integrated", [False, True])
def test_wrapped_drf_view_never_uses_session_authority(shape, integrated):
    callback = PlainAPI.as_view(permission_classes=[RebacIdentity] if integrated else [AllowAny])
    observations = []

    # Capture before DRF authentication without granting the wrapper metadata.
    class Observe(PlainAPI):
        permission_classes = callback.initkwargs["permission_classes"]

        def dispatch(self, request, *args, **kwargs):
            observations.append(snapshot())
            return super().dispatch(request, *args, **kwargs)

    with security_world(ZED), routed(wrap_callback(Observe.as_view(), shape)):
        session, api, token = identities()
        client = APIClient()
        client.force_login(session)
        client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
        before = PermissionAuditEvent.objects.filter(kind="sudo.bypass").count()
        response = client.get("/probe/")
        assert response.status_code == 200
        assert observations == [{"actor": str(anonymous_actor()), "sudo": False, "rows": []}]
        assert response.json()["rows"] == ([{"id": 2}] if integrated else [])
        assert response.json()["actor"] == (
            f"auth/user:{api.pk}" if integrated else str(anonymous_actor())
        )
        assert PermissionAuditEvent.objects.filter(kind="sudo.bypass").count() == before
        warnings = [issue for issue in run_checks(tags=["urls"]) if issue.id == "rebac.W018"]
        assert len(warnings) == (
            0
            if integrated
            and shape in {"wrapped-chain", "view-class", "null-cls", "conflicting-cls"}
            else 1
        )


@pytest.mark.contract("INT.drf-no-actor", "SCHEMA.checks-silenced", "SCHEMA.W018")
def test_identity_warning_understands_composition_roots_and_suffixes():
    class AlwaysFirst(BasePermission):
        def has_permission(self, request, view):
            raise AssertionError("a startup check must not execute permissions")

    urls = ModuleType("composed_permission_urls")
    urls.urlpatterns = format_suffix_patterns(
        [
            path("and/", PlainAPI.as_view(permission_classes=[AlwaysFirst & RebacIdentity])),
            path(
                "and-reverse/", PlainAPI.as_view(permission_classes=[RebacIdentity & AlwaysFirst])
            ),
            path("or-safe/", PlainAPI.as_view(permission_classes=[RebacIdentity | RebacIdentity])),
            path("or-unsafe/", PlainAPI.as_view(permission_classes=[AlwaysFirst | RebacIdentity])),
            path("missing/", PlainAPI.as_view(permission_classes=[AllowAny])),
            path("root/", APIRootView.as_view()),
        ]
    )
    with override_settings(ROOT_URLCONF=urls):
        issues = [issue for issue in run_checks(tags=["urls"]) if issue.id == "rebac.W018"]
        assert len(issues) == 2
        assert any("or-unsafe/" in issue.msg for issue in issues)
        assert any("missing/" in issue.msg for issue in issues)


class InnerAuthority:
    """An application middleware that opens its own ambient scope."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        with actor_context(request.user), sudo(reason="explicit inner middleware scope"):
            return self.get_response(request)


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("INT.drf-no-actor", "ENF.middleware-actor", "ENF.request-entry-anonymous")
@pytest.mark.parametrize("wrapped", [False, True])
def test_drf_boundary_reasserts_anonymous_after_inner_middleware(wrapped):
    callback = PlainAPI.as_view(permission_classes=[AllowAny])
    if wrapped:
        callback = wrap_callback(callback, "closure")
    with (
        security_world(ZED),
        routed(
            callback,
            MIDDLEWARE=[
                *HTTP_SETTINGS["MIDDLEWARE"],
                "spec.test_security_request_entry.InnerAuthority",
            ],
        ),
    ):
        session, _, token = identities()
        client = APIClient()
        client.force_login(session)
        client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
        response = client.get("/probe/")
        assert response.status_code == 200
        assert response.json() == {
            "actor": str(anonymous_actor()),
            "render_actor": str(anonymous_actor()),
            "rows": [],
        }
        assert not is_sudo()
        assert current_actor() is None
