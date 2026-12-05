"""Ordinary Django callbacks and stock admin pages retain the resolved identity."""

from functools import partial, wraps
from types import ModuleType

import pytest
from django.contrib.admin import AdminSite
from django.core.checks import run_checks
from django.http import JsonResponse
from django.test import override_settings
from django.test.signals import template_rendered
from django.urls import path
from rest_framework.test import APIClient

from rebac import current_actor, is_sudo, to_subject_ref
from rebac.models import PermissionAuditEvent
from spec.app.models import Doc
from spec.security import security_world
from spec.test_security_drf import HTTP_SETTINGS, ZED, identities, routed
from spec.test_security_request_entry import snapshot


def django_view(request, *args, **kwargs):
    return JsonResponse(snapshot())


def ordinary_callback(shape):
    class Views:
        def view(self, request, **kwargs):
            return django_view(request, **kwargs)

        def __call__(self, request, **kwargs):
            return self.view(request, **kwargs)

    def closure(request, **kwargs):
        return target(request, **kwargs)

    target = Views().view
    return {
        "variadic": django_view,
        "partial": partial(django_view, marker=True),
        "bound": target,
        "partial-bound": partial(target, marker=True),
        "callable": Views(),
        "closure": closure,
        "wrapped": wraps(target)(lambda request, **kwargs: target(request, **kwargs)),
    }[shape]


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("ENF.middleware-actor", "AUDIT.superuser-request", "INT.drf-no-actor")
@pytest.mark.parametrize(
    "shape", ["variadic", "partial", "bound", "partial-bound", "callable", "closure", "wrapped"]
)
@pytest.mark.parametrize("superuser", [False, True])
@override_settings(REBAC_AUDIT_BYPASSES=True)
def test_ordinary_django_callbacks_keep_session_identity(shape, superuser):
    with security_world(ZED), routed(ordinary_callback(shape)):
        user, _, _ = identities()
        user.is_superuser = superuser
        user.save(update_fields=["is_superuser"])
        client = APIClient()
        client.force_login(user)
        before = PermissionAuditEvent.objects.filter(kind="sudo.bypass").count()
        response = client.get("/probe/")
        assert response.status_code == 200
        assert response.json() == {
            "actor": str(to_subject_ref(user)),
            "sudo": superuser,
            "rows": [{"id": 1}, {"id": 2}] if superuser else [{"id": 1}],
        }
        assert PermissionAuditEvent.objects.filter(kind="sudo.bypass").count() == before + int(
            superuser
        )
        assert not [issue for issue in run_checks(tags=["urls"]) if issue.id == "rebac.W018"]
        assert current_actor() is None
        assert not is_sudo()


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("ENF.middleware-actor", "AUDIT.superuser-request", "INT.drf-no-actor")
@pytest.mark.parametrize(
    "route",
    [
        "",
        "spec_app/",
        "spec_app/doc/",
        "spec_app/doc/1/change/",
        "spec_app/doc/add/",
        "spec_app/doc/1/history/",
    ],
    ids=["index", "app-index", "change-list", "change", "add", "history"],
)
@override_settings(REBAC_AUDIT_BYPASSES=True)
def test_stock_admin_views_keep_superuser_identity(route):
    site = AdminSite(name="spec_admin")
    site.register(Doc)
    urls = ModuleType("stock_admin_urls")
    urls.urlpatterns = [path("admin/", site.urls)]
    observations = []

    def observe(sender, **kwargs):
        observations.append(snapshot())

    with (
        security_world(ZED),
        override_settings(
            **{
                **HTTP_SETTINGS,
                "ROOT_URLCONF": urls,
                "MIDDLEWARE": [
                    *HTTP_SETTINGS["MIDDLEWARE"],
                    "django.contrib.messages.middleware.MessageMiddleware",
                ],
                "TEMPLATES": [
                    {
                        "BACKEND": "django.template.backends.django.DjangoTemplates",
                        "APP_DIRS": True,
                        "OPTIONS": {
                            "context_processors": [
                                "django.template.context_processors.request",
                                "django.contrib.auth.context_processors.auth",
                                "django.contrib.messages.context_processors.messages",
                            ]
                        },
                    }
                ],
                "STATIC_URL": "/static/",
            }
        ),
    ):
        user, _, _ = identities()
        user.is_staff = True
        user.save(update_fields=["is_staff"])
        client = APIClient()
        client.force_login(user)
        before = PermissionAuditEvent.objects.filter(kind="sudo.bypass").count()
        template_rendered.connect(observe, weak=False)
        try:
            response = client.get(f"/admin/{route}")
        finally:
            template_rendered.disconnect(observe)
        assert response.status_code == 200
        assert observations
        assert all(
            state
            == {"actor": str(to_subject_ref(user)), "sudo": True, "rows": [{"id": 1}, {"id": 2}]}
            for state in observations
        )
        assert PermissionAuditEvent.objects.filter(kind="sudo.bypass").count() == before + 1
        assert not [issue for issue in run_checks(tags=["urls"]) if issue.id == "rebac.W018"]
        assert current_actor() is None
        assert not is_sudo()
