"""Boundary discovery is bounded, safe to inspect and cached per callback."""

import gc
import math
from io import StringIO
from types import SimpleNamespace
from weakref import ref

import pytest
from django.contrib.auth.models import AnonymousUser
from django.core.checks import run_checks
from django.core.management import call_command
from django.http import JsonResponse
from django.test import RequestFactory, override_settings
from rest_framework.permissions import AllowAny
from rest_framework.test import APIClient
from rest_framework.views import APIView

from rebac import SubjectRef, anonymous_actor, current_actor, is_sudo, to_subject_ref
from rebac.middleware import ActorMiddleware
from spec.security import security_world
from spec.test_security_drf import ZED, identities, routed
from spec.test_security_request_entry import snapshot


def optional_import_view(direct):
    missing = None

    def optional_helper(enabled=False):
        if enabled:
            return missing()  # noqa: F821 — deliberately emptied closure cell
        return "unavailable"

    def view(request):
        # Both a directly empty cell and a helper with an empty cell occur in
        # optional-import decorators. Neither branch runs for this request.
        if direct and request.GET.get("optional"):
            return missing()  # noqa: F821 — deliberately emptied closure cell
        optional_helper()
        assert len([math.sqrt(4)]) == 1  # Builtin and C function references.
        return JsonResponse(snapshot())

    def helper_only(request):
        optional_helper()
        assert len([math.sqrt(4)]) == 1
        return JsonResponse(snapshot())

    del missing
    return view if direct else helper_only


@pytest.mark.django_db(transaction=True)
@pytest.mark.contract("ENF.middleware-actor", "AUDIT.superuser-request", "SCHEMA.W018")
@pytest.mark.parametrize("direct", [False, True], ids=["helper-cell", "view-cell"])
@pytest.mark.parametrize("first", ["check", "request"])
@pytest.mark.parametrize("superuser", [False, True])
def test_unreadable_closures_do_not_break_checks_or_requests(direct, first, superuser):
    callback = optional_import_view(direct)
    with security_world(ZED), routed(callback):
        user, _, _ = identities()
        user.is_superuser = superuser
        user.save(update_fields=["is_superuser"])
        client = APIClient()
        client.force_login(user)

        def check():
            call_command("check", tags=["urls"], stdout=StringIO(), stderr=StringIO())
            assert not [issue for issue in run_checks(tags=["urls"]) if issue.id == "rebac.W018"]

        def request():
            response = client.get("/probe/")
            assert response.status_code == 200
            assert response.json() == {
                "actor": str(to_subject_ref(user)),
                "sudo": superuser,
                "rows": [{"id": 1}, {"id": 2}] if superuser else [{"id": 1}],
            }
            assert current_actor() is None
            assert not is_sudo()

        for operation in [check, request] if first == "check" else [request, check]:
            operation()


def resolved_actor(request):
    """A consumer resolver, also usable without a database in boundary probes."""
    return SubjectRef.of("auth/user", "resolved")


def observe_boundary(callback):
    request = RequestFactory().get("/probe/")
    request.user = AnonymousUser()

    def get_response(request):
        middleware.process_view(request, callback, (), {})
        return current_actor(), is_sudo()

    middleware = ActorMiddleware(get_response)
    return middleware(request)


RESOLVER = "spec.test_view_detection.resolved_actor"


@pytest.mark.contract("ENF.middleware-actor", "INT.drf-wrapped-view", "SCHEMA.W018")
@pytest.mark.parametrize("metadata", [False, True])
def test_helper_naming_an_api_class_does_not_classify_its_caller(metadata):
    class MentionedAPI(APIView):
        permission_classes = (AllowAny,)

    def helper():
        return MentionedAPI.__name__

    def ordinary(request):
        return JsonResponse({"name": helper(), "actor": str(current_actor())})

    if metadata:
        # The same helper graph, with an explicit boundary, must still identify
        # DRF. This does not execute either the view or its helper during checks.
        ordinary.view_class = MentionedAPI
    with routed(ordinary, REBAC_ACTOR_RESOLVER=RESOLVER):
        issues = [issue for issue in run_checks(tags=["urls"]) if issue.id == "rebac.W018"]
        assert len(issues) == int(metadata)
        expected = anonymous_actor() if metadata else resolved_actor(None)
        assert observe_boundary(ordinary) == (expected, False)
        response = APIClient().get("/probe/")
        assert response.status_code == 200
        assert response.json() == {"name": "MentionedAPI", "actor": str(expected)}


@pytest.mark.contract("ENF.middleware-actor", "INT.drf-wrapped-view", "SCHEMA.W018")
def test_an_empty_cell_does_not_hide_other_direct_drf_references():
    class Target(APIView):
        permission_classes = (AllowAny,)

    missing = None
    target = Target.as_view()

    def callback(request):
        if request.GET.get("optional"):
            return missing()  # noqa: F821 — deliberately emptied closure cell
        return target(request)

    del missing
    with routed(callback, REBAC_ACTOR_RESOLVER=RESOLVER):
        assert observe_boundary(callback) == (anonymous_actor(), False)
        assert len([issue for issue in run_checks(tags=["urls"]) if issue.id == "rebac.W018"]) == 1


class OpaqueView:
    @property
    def __wrapped__(self):
        raise ValueError("metadata descriptor must not execute")

    @property
    def cls(self):
        raise TypeError("metadata descriptor must not execute")

    def __call__(self, request):
        return JsonResponse({"actor": str(current_actor())})


@pytest.mark.contract("ENF.middleware-actor", "SCHEMA.W018")
def test_unreadable_metadata_descriptors_are_not_executed():
    callback = OpaqueView()
    with routed(callback, REBAC_ACTOR_RESOLVER=RESOLVER):
        call_command("check", tags=["urls"], stdout=StringIO(), stderr=StringIO())
        assert observe_boundary(callback) == (resolved_actor(None), False)
        assert APIClient().get("/probe/").json() == {"actor": str(resolved_actor(None))}


@pytest.mark.contract("ENF.middleware-actor", "SCHEMA.W018")
@pytest.mark.parametrize("callback", [len, math.sqrt])
def test_non_python_callbacks_can_be_classified(callback):
    with routed(callback, REBAC_ACTOR_RESOLVER=RESOLVER):
        call_command("check", tags=["urls"], stdout=StringIO(), stderr=StringIO())
        assert observe_boundary(callback) == (resolved_actor(None), False)


@pytest.mark.contract("ENF.middleware-actor", "INT.drf-wrapped-view", "SCHEMA.W018")
@pytest.mark.parametrize("shape", ["attribute", "dict"])
@pytest.mark.parametrize("metadata", [False, True])
def test_hidden_targets_require_explicit_metadata(shape, metadata):
    class Target(APIView):
        permission_classes = (AllowAny,)

    if shape == "attribute":
        holder = SimpleNamespace(callback=Target.as_view())

        def callback(request):
            return holder.callback(request)

    else:
        targets = {"api": Target.as_view()}

        def callback(request):
            return targets["api"](request)

    if metadata:
        callback.view_class = Target
    with routed(callback, REBAC_ACTOR_RESOLVER=RESOLVER):
        expected = anonymous_actor() if metadata else resolved_actor(None)
        assert observe_boundary(callback) == (expected, False)
        issues = [issue for issue in run_checks(tags=["urls"]) if issue.id == "rebac.W018"]
        assert len(issues) == int(metadata)


class EqualCallbacks:
    __slots__ = ("view_class",)

    def __init__(self, view_class=None):
        self.view_class = view_class

    def __eq__(self, other):
        return True

    def __hash__(self):
        return 1

    def __call__(self, request):
        return None


class WeakEqualCallbacks(EqualCallbacks):
    __slots__ = ("__weakref__",)


class UnhashableCallbacks(WeakEqualCallbacks):
    __slots__ = ()
    __hash__ = None


def function_callback(view_class=None):
    def callback(request):
        return None

    callback.view_class = view_class
    return callback


@pytest.mark.contract("ENF.middleware-actor", "INT.drf-wrapped-view", "SCHEMA.W018")
@pytest.mark.parametrize(
    "factory", [function_callback, EqualCallbacks, WeakEqualCallbacks, UnhashableCallbacks]
)
def test_checks_and_requests_share_classification_by_callback_identity(factory):
    class Target(APIView):
        permission_classes = (AllowAny,)

    ordinary = factory()
    with routed(ordinary, REBAC_ACTOR_RESOLVER=RESOLVER):
        assert not [issue for issue in run_checks(tags=["urls"]) if issue.id == "rebac.W018"]
        # Boundary metadata is fixed at the first classification. This mutation
        # makes a repeated traversal observable without inspecting library code.
        ordinary.view_class = Target
        for _ in range(3):
            assert observe_boundary(ordinary) == (resolved_actor(None), False)

    replacement = factory(Target)
    with routed(replacement, REBAC_ACTOR_RESOLVER=RESOLVER):
        assert observe_boundary(replacement) == (anonymous_actor(), False)
        assert len([issue for issue in run_checks(tags=["urls"]) if issue.id == "rebac.W018"]) == 1
        # Equal callable objects cannot borrow one another's authority.
        assert observe_boundary(ordinary) == (resolved_actor(None), False)


@pytest.mark.contract("ENF.middleware-actor", "INT.drf-wrapped-view")
@pytest.mark.parametrize("drf", [False, True])
def test_classification_does_not_retain_weakly_referencable_callbacks(drf):
    class Target(APIView):
        permission_classes = (AllowAny,)

    callback = function_callback(Target if drf else None)
    reference = ref(callback)
    with override_settings(REBAC_ACTOR_RESOLVER=RESOLVER):
        expected = anonymous_actor() if drf else resolved_actor(None)
        assert observe_boundary(callback) == (expected, False)
    del callback
    gc.collect()
    assert reference() is None


@pytest.mark.contract("ENF.middleware-actor", "SCHEMA.W018")
def test_unreadable_helper_type_does_not_break_classification():
    class Helper:
        @property
        def __class__(self):
            raise ValueError("unreadable helper type")

        def __call__(self, request):
            return JsonResponse({"actor": str(current_actor())})

    helper = Helper()

    def callback(request):
        return helper(request)

    with routed(callback, REBAC_ACTOR_RESOLVER=RESOLVER):
        call_command("check", tags=["urls"], stdout=StringIO(), stderr=StringIO())
        assert observe_boundary(callback) == (resolved_actor(None), False)
        assert APIClient().get("/probe/").json() == {"actor": str(resolved_actor(None))}
