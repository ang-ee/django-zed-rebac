"""Real DRF view lifetimes for the identity specification."""

from django.urls import path
from rest_framework import serializers, viewsets
from rest_framework.authentication import (
    BasicAuthentication,
    SessionAuthentication,
    TokenAuthentication,
)
from rest_framework.response import Response

from rebac import current_actor
from rebac.drf import RebacFilterBackend, RebacPermission, RebacViewMixin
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
