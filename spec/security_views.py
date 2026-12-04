"""Real DRF view lifetimes for the identity specification."""

from django.shortcuts import get_object_or_404
from django.urls import path
from rest_framework import serializers, viewsets
from rest_framework.authentication import (
    BasicAuthentication,
    SessionAuthentication,
    TokenAuthentication,
)
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from rebac import current_actor
from rebac.drf import RebacFilterBackend, RebacIdentity, RebacPermission, RebacViewMixin
from spec.app.models import Doc


class DocSerializer(serializers.ModelSerializer):
    folder = serializers.IntegerField(source="folder_id")

    class Meta:
        model = Doc
        fields = ("id", "folder")


class Docs(RebacViewMixin, viewsets.ModelViewSet):
    queryset = Doc.objects.all()
    serializer_class = DocSerializer
    permission_classes = (RebacPermission,)
    filter_backends = (RebacFilterBackend,)

    def list(self, request, *args, **kwargs):
        response = super().list(request, *args, **kwargs)
        return Response({"actor": str(current_actor()), "rows": response.data})


class Tokens(Docs):
    authentication_classes = (TokenAuthentication,)


class Basics(Docs):
    authentication_classes = (BasicAuthentication,)


class Sessions(Docs):
    authentication_classes = (SessionAuthentication,)


urlpatterns = [
    path(f"{name}/", view.as_view({"get": "list", "post": "create"}))
    for name, view in (("token", Tokens), ("basic", Basics), ("session", Sessions))
] + [
    path(f"{name}/<int:pk>/", view.as_view({"get": "retrieve"}))
    for name, view in (("token", Tokens), ("basic", Basics), ("session", Sessions))
]

# Deliberately no REBAC integration bases, permissions or filter backends.


class Unintegrated(viewsets.ViewSet):
    authentication_classes = (TokenAuthentication,)
    permission_classes = (AllowAny,)

    def list(self, request):
        return Response({"actor": str(current_actor()), "rows": list(Doc.objects.values("id"))})

    def destroy(self, request, pk=None):
        get_object_or_404(Doc.objects.all(), pk=pk).delete()
        return Response(status=204)


class ActorRenderer(JSONRenderer):
    def render(self, data, accepted_media_type=None, renderer_context=None):
        if data is None:
            return super().render(data, accepted_media_type, renderer_context)
        data = {**data, "render_actor": str(current_actor())}
        if data.get("raise"):
            raise RuntimeError(f"render failed as {current_actor()}")
        return super().render(data, accepted_media_type, renderer_context)


class PlainAPI(APIView):
    authentication_classes = (TokenAuthentication,)
    permission_classes = (RebacIdentity,)
    renderer_classes = (ActorRenderer,)

    def get(self, request):
        return Response({"actor": str(current_actor()), "rows": Doc.objects.values("id")})

    def post(self, request):
        return Response(status=201)  # No model save: application owns its operation's gate.


@api_view(["GET"])
@authentication_classes([TokenAuthentication])
@permission_classes([RebacPermission])
def function_view(request):
    return Response({"actor": str(current_actor()), "rows": list(Doc.objects.values("id"))})


urlpatterns += [
    path("unintegrated/", Unintegrated.as_view({"get": "list"})),
    path("unintegrated/<int:pk>/", Unintegrated.as_view({"delete": "destroy"})),
    path("plain/", PlainAPI.as_view()),
    path("function/", function_view),
]


def delegated_resolver(request):
    from rebac import SubjectRef, chain_resolvers

    def key(req):
        # The resolver must receive the authenticated DRF envelope.
        if getattr(req, "authenticators", None) and req.user.is_authenticated:
            return SubjectRef.of("auth/apikey", "limited")
        return None

    from rebac.actors import default_resolver

    return chain_resolvers(key, default_resolver)(request)


def declining_resolver(request):
    return None


class IdentityOnly(Unintegrated):
    permission_classes = (RebacIdentity,)


class FilterOnly(Tokens):
    permission_classes = (AllowAny,)


urlpatterns += [
    path("identity/", IdentityOnly.as_view({"get": "list"})),
    path("filter-only/", FilterOnly.as_view({"get": "list"})),
]


async def async_resolver(request):
    from asgiref.sync import sync_to_async

    from rebac.actors import default_resolver

    return await sync_to_async(default_resolver)(request)


def forbidden_resolver(request):
    raise AssertionError("disabled enforcement must not resolve actors")
